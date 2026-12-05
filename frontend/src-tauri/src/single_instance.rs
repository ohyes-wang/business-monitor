use std::io;
use std::marker::PhantomData;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::Path;
use std::ptr;
use std::rc::Rc;
use std::sync::Arc;
use windows_sys::Win32::Foundation::{WAIT_ABANDONED_0, WAIT_OBJECT_0, WAIT_TIMEOUT};
use windows_sys::Win32::System::Threading::{
    CreateEventW, CreateMutexW, ReleaseMutex, SetEvent, WaitForSingleObject, INFINITE,
};

pub(super) struct InstanceGuard {
    mutex: OwnedHandle,
    // A Windows mutex must be released on the thread that acquired it.
    _owner_thread: PhantomData<Rc<()>>,
}

impl Drop for InstanceGuard {
    fn drop(&mut self) {
        unsafe { ReleaseMutex(self.mutex.as_raw_handle()) };
    }
}

#[derive(Clone)]
pub(super) struct Activation(Arc<OwnedHandle>);

impl Activation {
    pub(super) fn signal(&self) -> io::Result<()> {
        if unsafe { SetEvent(self.0.as_raw_handle()) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    pub(super) fn wait(&self) -> bool {
        unsafe { WaitForSingleObject(self.0.as_raw_handle(), INFINITE) == WAIT_OBJECT_0 }
    }
}

pub(super) fn claim(base_dir: &Path) -> io::Result<Option<(InstanceGuard, Activation)>> {
    let canonical = base_dir.canonicalize()?;
    let normalized = canonical.to_string_lossy().to_lowercase();
    // Keep the object names stable across builds and independent across data directories.
    let scope = normalized
        .bytes()
        .fold(0xcbf29ce484222325u64, |hash, byte| {
            (hash ^ u64::from(byte)).wrapping_mul(0x100000001b3)
        });
    let name = |kind: &str| {
        format!(r"Local\io.github.ohyes-wang.jkxt-public.{scope:016x}.{kind}")
            .encode_utf16()
            .chain(std::iter::once(0))
            .collect::<Vec<_>>()
    };

    // Create the activation event first so an early duplicate can signal before the UI is ready.
    let event = unsafe { CreateEventW(ptr::null(), 0, 0, name("activate").as_ptr()) };
    if event.is_null() {
        return Err(io::Error::last_os_error());
    }
    let activation = Activation(Arc::new(unsafe { OwnedHandle::from_raw_handle(event) }));

    let mutex = unsafe { CreateMutexW(ptr::null(), 0, name("instance").as_ptr()) };
    if mutex.is_null() {
        return Err(io::Error::last_os_error());
    }
    let mutex = unsafe { OwnedHandle::from_raw_handle(mutex) };
    match unsafe { WaitForSingleObject(mutex.as_raw_handle(), 0) } {
        WAIT_OBJECT_0 | WAIT_ABANDONED_0 => Ok(Some((
            InstanceGuard {
                mutex,
                _owner_thread: PhantomData,
            },
            activation,
        ))),
        WAIT_TIMEOUT => {
            activation.signal()?;
            Ok(None)
        }
        _ => Err(io::Error::last_os_error()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duplicate_signals_the_primary_and_guard_release_allows_restart() {
        let path = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        std::fs::create_dir(&path).unwrap();
        let (guard, activation) = claim(&path).unwrap().unwrap();

        let duplicate_path = path.join(".");
        assert!(
            std::thread::spawn(move || claim(&duplicate_path).unwrap().is_none())
                .join()
                .unwrap()
        );
        assert_eq!(
            unsafe { WaitForSingleObject(activation.0.as_raw_handle(), 0) },
            WAIT_OBJECT_0
        );
        drop(guard);

        // The next instance can claim ownership while an event handle is still open.
        assert!(claim(&path).unwrap().is_some());
        std::fs::remove_dir(&path).unwrap();
    }
}
