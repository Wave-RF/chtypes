//! `chtypes`: the command line over the v1 fetch layer
//! (`docs/guides/fetch-v1.md`). The commands, their flags and their exit
//! statuses are `src/cli.rs`.

// The fetch layer's unit tests run in the library's own test program
// (src/lib.rs); here this macro leaves them out.
macro_rules! layer_unit_tests {
    ($($tests:tt)*) => {};
}

// The fetch layer is not public API, so the binary compiles it in under its
// own crate root, the same way the conformance suites do.
#[path = "ocifetch/mod.rs"]
mod ocifetch;

mod cli;

fn main() -> std::process::ExitCode {
    let argv: Result<Vec<String>, _> = std::env::args_os()
        .skip(1)
        .map(std::ffi::OsString::into_string)
        .collect();
    match argv {
        Ok(argv) => cli::run(&argv).into(),
        Err(_) => cli::not_text().into(),
    }
}
