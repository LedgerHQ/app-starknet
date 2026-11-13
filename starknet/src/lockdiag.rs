//! Auto-lock delay, with optional diagnostics.
//!
//! Uses `UxEvent::delay_lock` (SDK 1.44.1+). Before 1.44.1 the SDK's
//! `UxEvent::DelayLock` never set `G_ux_params.len`, so the OS could drop the
//! delay, and it hardcoded 10 s.
//!
//! On device, a request only takes effect when `now + delay_ms` is later than
//! the current auto-lock deadline. With the SDK's 10 s, requests only count in
//! the last seconds before that deadline, and on Flex (4-5.5 s per APDU of a
//! long stream) they did not keep up: the device locked mid-stream or on the
//! blind-signing warning. 60 s kept it awake through the stream in tests,
//! and leaves the user time to react to the review.
//!
//! Feature `lockdiag`: keep the result of each request, readable with INS 0x7F.

use ledger_device_sdk::uxapp::UxEvent;

pub const LOCK_DELAY_MS: u32 = 60_000;

/// Where a delay request comes from, logged with it.
#[derive(Clone, Copy)]
#[repr(u8)]
pub enum Origin {
    /// A parsing stage (one per APDU after P1=0).
    Step = 0x01,
    /// Right before the blind-signing review.
    Blind = 0x02,
}

/// Pushes back the auto-lock timer.
pub fn delay_lock(origin: Origin) {
    let status = UxEvent::delay_lock(LOCK_DELAY_MS);
    #[cfg(feature = "lockdiag")]
    diag::record(origin as u8, status);
    #[cfg(not(feature = "lockdiag"))]
    let _ = (origin, status);
}

#[cfg(feature = "lockdiag")]
pub mod diag {
    use alloc::vec::Vec;

    const N: usize = 32;

    struct Log {
        count: u32,
        // [origin, seq (low byte), UX last status]
        entries: [[u8; 3]; N],
    }

    static mut LOG: Log = Log {
        count: 0,
        entries: [[0; 3]; N],
    };

    fn log() -> &'static mut Log {
        let ptr = &raw mut LOG;
        // SAFETY: single-threaded app; no reference to LOG outlives a call.
        unsafe { &mut *ptr }
    }

    pub fn record(origin: u8, status: u32) {
        let log = log();
        let seq = log.count;
        log.entries[seq as usize % N] = [origin, seq as u8, status as u8];
        log.count = seq.wrapping_add(1);
    }

    pub fn reset() {
        let log = log();
        log.count = 0;
        log.entries = [[0; 3]; N];
    }

    /// count (u32 BE) | delay_ms (u32 BE) | up to 32 entries of 3 bytes, oldest first.
    pub fn dump() -> Vec<u8> {
        let log = log();
        let mut out = Vec::with_capacity(8 + 3 * N);
        out.extend_from_slice(&log.count.to_be_bytes());
        out.extend_from_slice(&super::LOCK_DELAY_MS.to_be_bytes());
        let n = (log.count as usize).min(N);
        let start = log.count as usize - n;
        for i in start..start + n {
            out.extend_from_slice(&log.entries[i % N]);
        }
        out
    }
}
