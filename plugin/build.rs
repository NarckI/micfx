// Link against the system speexdsp runtime. Debian ships only libspeexdsp.so.1
// unless the -dev package is installed, so link to the versioned name directly.
fn main() {
    println!("cargo:rustc-link-arg=-l:libspeexdsp.so.1");
    println!("cargo:rerun-if-changed=build.rs");
}
