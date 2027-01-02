//! The files of the fetch layer's unit tests, for `cargo fmt`, which finds a file
//! only through a plain `mod` and doesn't look inside `layer_unit_tests!`
//! (src/lib.rs). This module is never compiled. A new file goes in here too.

mod checked_names;
mod composite_tests;
mod dsse_tests;
mod ensure_allow_unsigned;
mod ensure_cache_roots;
mod ensure_cache_strict;
mod ensure_checked_names;
mod ensure_entry_trust;
mod ensure_own_record;
mod ensure_preseed_scan;
mod ensure_revocation_kept;
mod ensure_trust_list;
mod entrypolicy_tests;
mod goldens_tests;
mod hold_tests;
mod http_tests;
mod json_tests;
mod layout_tests;
mod lock_tests;
mod oci_tests;
mod printed_tests;
mod prune_tests;
mod referrers_tests;
mod retired_tests;
mod revocation_tests;
mod transport_tests;
mod trust_tests;
mod unpack_tests;
mod url_tests;
