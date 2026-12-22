//! Pre-fork command, environment, and PATH preparation for `unix_detach`.

use std::ffi::{CString, OsString};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

pub(super) struct PreparedExec {
    pub(super) cwd: CString,
    _argv_cstrs: Vec<CString>,
    pub(super) argv_ptrs: Vec<*const libc::c_char>,
    pub(super) sh_argv_ptrs: Vec<*const libc::c_char>,
    _envp_cstrs: Vec<CString>,
    pub(super) envp_ptrs: Vec<*const libc::c_char>,
    _candidate_cstrs: Vec<CString>,
    pub(super) candidate_ptrs: Vec<*const libc::c_char>,
    pub(super) explicit_path: bool,
}

impl PreparedExec {
    pub(super) fn new(
        program: &str,
        args: &[String],
        cwd: &Path,
        env: &[(OsString, OsString)],
    ) -> io::Result<Self> {
        if program.is_empty() {
            return Err(io::Error::from_raw_os_error(libc::ENOENT));
        }
        let cwd = to_cstring(cwd.as_os_str().as_bytes())?;
        let mut argv_cstrs = Vec::with_capacity(args.len() + 1);
        argv_cstrs.push(to_cstring(program.as_bytes())?);
        for arg in args {
            argv_cstrs.push(to_cstring(arg.as_bytes())?);
        }
        let mut argv_ptrs: Vec<*const libc::c_char> =
            argv_cstrs.iter().map(|s| s.as_ptr()).collect();
        argv_ptrs.push(std::ptr::null());
        let mut sh_argv_ptrs = Vec::with_capacity(argv_cstrs.len() + 2);
        sh_argv_ptrs.push(c"/bin/sh".as_ptr());
        sh_argv_ptrs.push(std::ptr::null());
        sh_argv_ptrs.extend(argv_cstrs.iter().skip(1).map(|s| s.as_ptr()));
        sh_argv_ptrs.push(std::ptr::null());

        let mut envp_cstrs = Vec::with_capacity(env.len());
        let mut path_value: Option<&[u8]> = None;
        for (key, value) in env {
            let k = key.as_bytes();
            let v = value.as_bytes();
            if k == b"PATH" {
                path_value = Some(v);
            }
            let mut entry = Vec::with_capacity(k.len() + 1 + v.len());
            entry.extend_from_slice(k);
            entry.push(b'=');
            entry.extend_from_slice(v);
            envp_cstrs.push(to_cstring(&entry)?);
        }
        let mut envp_ptrs: Vec<*const libc::c_char> =
            envp_cstrs.iter().map(|s| s.as_ptr()).collect();
        envp_ptrs.push(std::ptr::null());

        let explicit_path = program.as_bytes().contains(&b'/');
        let candidate_cstrs = resolve_candidates(program.as_bytes(), path_value)?;
        let candidate_ptrs: Vec<*const libc::c_char> =
            candidate_cstrs.iter().map(|s| s.as_ptr()).collect();

        Ok(Self {
            cwd,
            _argv_cstrs: argv_cstrs,
            argv_ptrs,
            sh_argv_ptrs,
            _envp_cstrs: envp_cstrs,
            envp_ptrs,
            _candidate_cstrs: candidate_cstrs,
            candidate_ptrs,
            explicit_path,
        })
    }
}

fn resolve_candidates(program: &[u8], path_env: Option<&[u8]>) -> io::Result<Vec<CString>> {
    if program.contains(&b'/') {
        return Ok(vec![to_cstring(program)?]);
    }
    let path = path_env.unwrap_or(b"/bin:/usr/bin");
    if path.is_empty() {
        return Ok(Vec::new());
    }
    let mut candidates = Vec::new();
    for dir in path.split(|&b| b == b':') {
        if dir.is_empty() {
            candidates.push(to_cstring(program)?);
        } else {
            let mut full = Vec::with_capacity(dir.len() + 1 + program.len());
            full.extend_from_slice(dir);
            if !dir.ends_with(b"/") {
                full.push(b'/');
            }
            full.extend_from_slice(program);
            candidates.push(to_cstring(&full)?);
        }
    }
    Ok(candidates)
}

fn to_cstring(bytes: &[u8]) -> io::Result<CString> {
    CString::new(bytes).map_err(|err| io::Error::new(io::ErrorKind::InvalidInput, err))
}
