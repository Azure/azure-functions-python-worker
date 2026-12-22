// Copyright (c) Microsoft Corporation. All rights reserved.
// Licensed under the MIT License.
//
// Best-effort read-ahead of the customer app at specialization. Importing the
// app is CPU-bound inside CPython, but on Azure the files come from a mounted
// package that can be slow to read the first time. When the environment reload
// request arrives, a background thread lists the app and reader threads read
// its importable files, so Python's imports hit the OS page cache. It runs
// once per process, nothing waits for it, and every error is ignored.

use std::ffi::OsStr;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::OnceLock;
use std::time::Instant;

use crate::log;

const MAX_READERS: usize = 4;
const MAX_BYTES: u64 = 256 * 1024 * 1024;
const EXTENSIONS: &[&str] = &["py", "pyc", "so", "pyd"];

static STARTED: AtomicBool = AtomicBool::new(false);
static PYTHON_TAGS: OnceLock<Tags> = OnceLock::new();

/// Cache tags of the embedded interpreter, used to skip bytecode and
/// extension modules built for other Python versions.
#[derive(Debug, Clone)]
struct Tags {
    cpython: String,
    cp: String,
}

impl Tags {
    fn new(major: u8, minor: u8) -> Self {
        Self {
            cpython: format!(".cpython-{major}{minor}"),
            cp: format!(".cp{major}{minor}"),
        }
    }
}

/// Record the embedded interpreter's version. Call once after Python starts.
pub fn set_python_version(major: u8, minor: u8) {
    let _ = PYTHON_TAGS.set(Tags::new(major, minor));
}

/// Start reading `app_dir` in the background and return immediately. Only the
/// first call per process does anything.
pub fn start(app_dir: &str) {
    if app_dir.is_empty() || STARTED.swap(true, Ordering::Relaxed) {
        return;
    }
    let root = PathBuf::from(app_dir);
    let readers = std::thread::available_parallelism()
        .map_or(1, usize::from)
        .clamp(1, MAX_READERS);
    let _ = std::thread::Builder::new()
        .name("r2p2-prefetch".into())
        .spawn(move || {
            let started = Instant::now();
            let listing = collect(&root, MAX_BYTES, PYTHON_TAGS.get());
            let (count, bytes) = read_all(&listing.files, readers);
            log::info(&format!(
                "R2P2 prefetch: read {count} of {} files ({} KiB) with {readers} readers \
                 in {} ms, capped={}",
                listing.files.len(),
                bytes / 1024,
                started.elapsed().as_millis(),
                listing.capped
            ));
        });
}

struct Listing {
    files: Vec<PathBuf>,
    capped: bool,
}

/// List importable files under `root` until they total `max_bytes`, then stop
/// walking. Symlinks are skipped (no loops), as are hidden directories other
/// than `.python_packages`.
fn collect(root: &Path, max_bytes: u64, tags: Option<&Tags>) -> Listing {
    let mut files = Vec::new();
    let mut total = 0u64;
    let mut pending = vec![root.to_path_buf()];
    while let Some(dir) = pending.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(kind) = entry.file_type() else {
                continue;
            };
            let name = entry.file_name();
            if kind.is_dir() {
                if !skip_dir(&name) {
                    pending.push(entry.path());
                }
            } else if kind.is_file() && wanted(&name, tags) {
                let len = entry.metadata().map(|m| m.len()).unwrap_or(0);
                if total + len > max_bytes {
                    return Listing {
                        files,
                        capped: true,
                    };
                }
                total += len;
                files.push(entry.path());
            }
        }
    }
    Listing {
        files,
        capped: false,
    }
}

fn skip_dir(name: &OsStr) -> bool {
    let name = name.to_string_lossy();
    name.starts_with('.') && name != ".python_packages"
}

fn wanted(name: &OsStr, tags: Option<&Tags>) -> bool {
    let name = name.to_string_lossy();
    let Some((_, ext)) = name.rsplit_once('.') else {
        return false;
    };
    if !EXTENSIONS.contains(&ext) {
        return false;
    }
    match tags {
        // e.g. mod.cpython-312.pyc or _core.cp312-win_amd64.pyd: another Python.
        Some(tags) => {
            let other_cpython = name.contains(".cpython-3") && !name.contains(&tags.cpython);
            let other_cp = name.contains(".cp3") && !name.contains(&tags.cp);
            !(other_cpython || other_cp)
        }
        None => true,
    }
}

/// Read every file with `readers` threads; returns (files read, bytes read).
fn read_all(files: &[PathBuf], readers: usize) -> (usize, u64) {
    let next = AtomicUsize::new(0);
    let done = AtomicUsize::new(0);
    let bytes = AtomicU64::new(0);
    std::thread::scope(|scope| {
        for _ in 0..readers.max(1) {
            scope.spawn(|| {
                let mut buffer = vec![0u8; 256 * 1024];
                while let Some(path) = files.get(next.fetch_add(1, Ordering::Relaxed)) {
                    if let Ok(read) = read_file(path, &mut buffer) {
                        done.fetch_add(1, Ordering::Relaxed);
                        bytes.fetch_add(read, Ordering::Relaxed);
                    }
                }
            });
        }
    });
    (done.into_inner(), bytes.into_inner())
}

fn read_file(path: &Path, buffer: &mut [u8]) -> std::io::Result<u64> {
    let mut file = fs::File::open(path)?;
    let mut total = 0u64;
    loop {
        match file.read(buffer)? {
            0 => return Ok(total),
            n => total += n as u64,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("r2p2-prefetch-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn write(path: &Path, len: usize) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, vec![b'x'; len]).unwrap();
    }

    fn relative(root: &Path, listing: Listing) -> Vec<String> {
        let mut found: Vec<_> = listing
            .files
            .into_iter()
            .map(|p| {
                p.strip_prefix(root)
                    .unwrap()
                    .to_string_lossy()
                    .replace('\\', "/")
            })
            .collect();
        found.sort();
        found
    }

    #[test]
    fn collects_importable_files_and_skips_hidden_dirs() {
        let root = temp_dir("collect");
        let site = root.join(".python_packages/lib/site-packages");
        write(&root.join("function_app.py"), 10);
        write(&root.join("host.json"), 10);
        write(&site.join("pkg/__init__.py"), 10);
        write(&site.join("pkg/_native.so"), 10);
        write(&root.join(".git/hooks/x.py"), 10);
        write(&root.join(".venv/lib/y.py"), 10);

        let listing = collect(&root, MAX_BYTES, None);
        assert!(!listing.capped);
        assert_eq!(
            relative(&root, listing),
            [
                ".python_packages/lib/site-packages/pkg/__init__.py",
                ".python_packages/lib/site-packages/pkg/_native.so",
                "function_app.py",
            ]
        );
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn skips_bytecode_and_extensions_for_other_pythons() {
        let root = temp_dir("tags");
        for name in [
            "mod.py",
            "__pycache__/mod.cpython-315.pyc",
            "__pycache__/mod.cpython-312.pyc",
            "_core.cpython-315-x86_64-linux-gnu.so",
            "_core.cpython-312-x86_64-linux-gnu.so",
            "_core.cp315-win_amd64.pyd",
            "_core.cp312-win_amd64.pyd",
            "_speedups.abi3.so",
        ] {
            write(&root.join(name), 1);
        }
        let tags = Tags::new(3, 15);
        assert_eq!(
            relative(&root, collect(&root, MAX_BYTES, Some(&tags))),
            [
                "__pycache__/mod.cpython-315.pyc",
                "_core.cp315-win_amd64.pyd",
                "_core.cpython-315-x86_64-linux-gnu.so",
                "_speedups.abi3.so",
                "mod.py",
            ]
        );
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn stops_walking_at_the_byte_limit() {
        let root = temp_dir("limit");
        for name in ["a.py", "b.py", "c.py"] {
            write(&root.join(name), 100);
        }
        let listing = collect(&root, 250, None);
        assert!(listing.capped);
        assert_eq!(listing.files.len(), 2);
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn reads_every_file_and_ignores_missing_ones() {
        let root = temp_dir("read");
        write(&root.join("a.py"), 300 * 1024);
        write(&root.join("b.py"), 5);
        let files = vec![root.join("a.py"), root.join("b.py"), root.join("gone.py")];
        assert_eq!(read_all(&files, 2), (2, 300 * 1024 + 5));
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn missing_or_empty_app_dir_is_harmless() {
        assert!(collect(Path::new("/definitely/not/here"), MAX_BYTES, None)
            .files
            .is_empty());
        start("");
        assert!(!STARTED.load(Ordering::Relaxed));
    }
}
