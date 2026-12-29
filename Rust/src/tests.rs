use super::{sd_image_read, sd_image_write};
use std::{cell::Cell, ptr, slice};

const SIZE: usize = 4096;
const CAPACITY: u64 = 3 * SIZE as u64;

// Standalone unit tests have no C host. Simulate availability only for
// policy selection and empty requests, which never invoke an Apple codec.
thread_local! {
    static AVAILABLE_POLICY: Cell<Option<u32>> = const { Cell::new(None) };
}

pub(super) fn sd_policy_available(policy: u32) -> i32 {
    assert!(
        matches!(policy, 4 | 5),
        "unexpected host availability check"
    );
    i32::from(AVAILABLE_POLICY.get() == Some(policy))
}

#[derive(Default)]
struct Store {
    slots: [Vec<u8>; 3],
    reads: usize,
    writes: usize,
}

impl Store {
    fn context(&mut self) -> u64 {
        ptr::from_mut(self) as u64
    }

    fn read(&mut self, policy: u32, at: u64, dst: &mut [u8]) -> i32 {
        // SAFETY: The fixture and destination live through this synchronous call.
        unsafe {
            sd_image_read(
                self.context(),
                CAPACITY,
                SIZE as u64,
                at,
                dst.as_mut_ptr(),
                dst.len(),
                policy,
            )
        }
    }

    fn write(&mut self, policy: u32, at: u64, src: &[u8]) -> i32 {
        // SAFETY: The fixture and source live through this synchronous call.
        unsafe {
            sd_image_write(
                self.context(),
                CAPACITY,
                SIZE as u64,
                at,
                src.as_ptr(),
                src.len(),
                policy,
            )
        }
    }
}

pub(super) unsafe extern "C" fn sd_fetch_block(
    ctx: u64,
    slot: u64,
    dst: *mut u8,
    size: usize,
) -> i32 {
    // SAFETY: Test entry points pass a unique Store pointer through the opaque context.
    let store = unsafe { &mut *(ctx as *mut Store) };
    store.reads += 1;
    let Some(payload) = store.slots.get(slot as usize) else {
        return -1;
    };
    if payload.len() <= size {
        // SAFETY: The engine lends size writable bytes disjoint from the stored copy.
        unsafe { ptr::copy_nonoverlapping(payload.as_ptr(), dst, payload.len()) }
    }
    payload.len() as i32
}

pub(super) unsafe extern "C" fn sd_store_block(
    ctx: u64,
    slot: u64,
    src: *const u8,
    len: usize,
) -> i32 {
    // SAFETY: A test Store owns all saved bytes and the input is borrowed only here.
    let store = unsafe { &mut *(ctx as *mut Store) };
    store.writes += 1;
    let Some(payload) = store.slots.get_mut(slot as usize) else {
        return 0;
    };
    *payload = unsafe { slice::from_raw_parts(src, len) }.to_vec();
    1
}

#[test]
fn preserve_edges_when_writing_across_three_slots() {
    for policy in 0..=3 {
        let mut store = Store::default();
        let mut expected = vec![b'a'; CAPACITY as usize];
        assert_eq!(store.write(policy, 0, &expected), 1);
        assert_eq!(store.reads, 0);
        assert_eq!(store.writes, 3);
        let update = vec![b'b'; SIZE + 2];
        assert_eq!(store.write(policy, SIZE as u64 - 1, &update), 1);
        assert_eq!(store.reads, 2);
        assert_eq!(store.writes, 6);
        expected[SIZE - 1..2 * SIZE + 1].copy_from_slice(&update);
        let mut read = vec![0; expected.len()];
        assert_eq!(store.read(policy, 0, &mut read), 1);
        assert_eq!(read, expected);
    }
}

#[test]
fn holes_survive_a_single_nonzero_byte_at_each_edge() {
    for policy in 0..=3 {
        for position in [0, SIZE / 2, SIZE - 1] {
            let mut store = Store::default();
            let mut input = [0; SIZE];
            input[position] = 1;
            assert_eq!(store.write(policy, 0, &input), 1);
            assert!(!store.slots[0].is_empty());
            assert_eq!(store.write(policy, position as u64, &[0]), 1);
            assert!(store.slots[0].is_empty());
            assert_eq!(store.read(policy, 0, &mut input), 1);
            assert_eq!(input, [0; SIZE]);
        }
    }
}

#[test]
fn reject_bad_geometry_before_touching_the_store() {
    let mut store = Store::default();
    let mut out = [0; 1];
    for (capacity, block, offset, policy) in [
        (0, 4096, 0, 1),
        (CAPACITY, 0, 0, 1),
        (CAPACITY, 2048, 0, 1),
        (CAPACITY, 6144, 0, 1),
        (CAPACITY - 1, 4096, 0, 1),
        (CAPACITY, 4096, u64::MAX, 1),
        (CAPACITY, 4096, CAPACITY, 1),
        (CAPACITY, 4096, 0, 6),
    ] {
        // SAFETY: The invalid parameters describe geometry only. The buffer
        // and the test context remain valid for a one-byte read.
        let rc = unsafe {
            sd_image_read(
                store.context(),
                capacity,
                block,
                offset,
                out.as_mut_ptr(),
                1,
                policy,
            )
        };
        assert_eq!(rc, 0);
    }
    assert_eq!(store.read(1, CAPACITY, &mut []), 1);
    assert_eq!(store.write(1, CAPACITY, &[]), 1);
    assert_eq!((store.reads, store.writes), (0, 0));
}

#[test]
fn gate_new_codecs_before_empty_requests_or_storage_access() {
    let mut store = Store::default();
    let mut out = [0x55];
    for (policy, codec) in [(4, 0xE05), (5, 0xD05)] {
        assert_eq!(super::algorithm(policy), None);
        assert_eq!(store.read(policy, CAPACITY, &mut []), 0);
        assert_eq!(store.write(policy, CAPACITY, &[]), 0);
        assert_eq!(store.read(policy, 0, &mut out), 0);
        assert_eq!(store.write(policy, 0, &[1]), 0);
        assert_eq!(out, [0x55]);

        AVAILABLE_POLICY.set(Some(policy));
        assert_eq!(super::algorithm(policy), Some(codec));
        assert_eq!(store.read(policy, CAPACITY, &mut []), 1);
        assert_eq!(store.write(policy, CAPACITY, &[]), 1);
        AVAILABLE_POLICY.set(None);
    }
    for unknown in [6, u32::MAX] {
        assert_eq!(store.read(unknown, CAPACITY, &mut []), 0);
        assert_eq!(store.write(unknown, CAPACITY, &[]), 0);
    }
    assert_eq!((store.reads, store.writes), (0, 0));
}

#[test]
fn reject_invalid_records_before_partial_update() {
    let mut store = Store::default();
    for malformed in [vec![3], vec![0; 32], vec![1; SIZE + 1]] {
        store.slots[0] = malformed.clone();
        for policy in 0..=3 {
            assert_eq!(store.write(policy, 0, &[9]), 0);
            assert_eq!(store.slots[0], malformed);
        }
    }
    assert_eq!(store.writes, 0);
}

#[test]
fn reuse_crosses_three_slots_and_agrees_with_allocating_calls() {
    for policy in 0..=3 {
        let mut store = Store::default();
        let bytes = super::scratch_bytes(super::algorithm(policy).unwrap(), true).max(16);
        let mut workspace = vec![u128::MAX; bytes.div_ceil(16)];
        let mut packed = [0x55; SIZE];
        let mut plain = [0x77; SIZE + 1];
        let mut check = [0x99; SIZE + 1];
        let mut expected = [0xab; CAPACITY as usize];
        assert_eq!(store.write(policy, 0, &expected), 1);
        let update = [0xcd; SIZE + 5];
        let at = SIZE - 2;
        expected[at..at + update.len()].copy_from_slice(&update);

        // SAFETY: Each initialized scratch allocation is exclusive for the call.
        let saved = unsafe {
            super::sd_image_write_reuse(
                store.context(),
                CAPACITY,
                SIZE as u64,
                at as u64,
                update.as_ptr(),
                update.len(),
                policy,
                workspace.as_mut_ptr().cast(),
                bytes,
                packed.as_mut_ptr(),
                packed.len(),
                plain.as_mut_ptr(),
                plain.len(),
                check.as_mut_ptr(),
                check.len(),
            )
        };
        assert_eq!(saved, 1);
        let mut read = [0; CAPACITY as usize];
        assert_eq!(store.read(policy, 0, &mut read), 1);
        assert_eq!(read, expected);
        read.fill(0);

        // SAFETY: The previous write has returned all borrowed buffers.
        let fetched = unsafe {
            super::sd_image_read_reuse(
                store.context(),
                CAPACITY,
                SIZE as u64,
                0,
                read.as_mut_ptr(),
                read.len(),
                policy,
                workspace.as_mut_ptr().cast(),
                bytes,
                packed.as_mut_ptr(),
                packed.len(),
                plain.as_mut_ptr(),
                plain.len(),
            )
        };
        assert_eq!(fetched, 1);
        assert_eq!(read, expected);
    }
}

#[test]
fn scratch_validation_rejects_aliases_and_insufficient_capacity() {
    let mut workspace = [0u128; 2];
    let mut packed = [0; SIZE];
    let mut plain = [0; SIZE + 1];
    let mut check = [0; SIZE + 1];
    let mut input = [0; SIZE];
    let io = (input.as_mut_ptr(), input.len());
    let mut buffers = super::Reuse {
        workspace: (workspace.as_mut_ptr().cast(), 16),
        packed: (packed.as_mut_ptr(), packed.len()),
        plain: (plain.as_mut_ptr(), plain.len()),
        check: Some((check.as_mut_ptr(), check.len())),
    };
    assert!(buffers.valid(io, SIZE, 16, true));
    assert!(!buffers.valid(io, SIZE, 17, true));
    assert!(!buffers.valid(buffers.packed, SIZE, 16, true));
    buffers.workspace.0 = buffers.workspace.0.wrapping_add(1);
    assert!(!buffers.valid(io, SIZE, 16, true));
    buffers.workspace.0 = workspace.as_mut_ptr().cast();
    buffers.check = Some(buffers.plain);
    assert!(!buffers.valid(io, SIZE, 16, true));
    buffers.check = None;
    assert!(buffers.valid(io, SIZE, 16, false));
    assert!(!buffers.valid(io, SIZE, 16, true));
    buffers.plain.1 -= 1;
    assert!(!buffers.valid(io, SIZE, 16, false));
}

#[test]
fn check_original_block_before_returning_or_editing_a_decoded_record() {
    // Python hashlib.sha256(b'a' * 4096).digest(), independent of the engine.
    let expected_digest: [u8; 32] = [
        0xc9, 0x3e, 0xee, 0x2d, 0x0d, 0xb0, 0x2f, 0x10, 0xac, 0xc7, 0x46, 0x0d, 0x95, 0x76, 0xe1,
        0x22, 0xdc, 0xf8, 0xcd, 0x53, 0xc4, 0xbf, 0x8d, 0xfc, 0xae, 0x1b, 0x3e, 0x74, 0xeb, 0xcf,
        0xff, 0x5a,
    ];
    for policy in 1..=3 {
        let mut store = Store::default();
        assert_eq!(store.write(policy, 0, &[b'a'; SIZE]), 1);
        let n = store.slots[0].len();
        assert!((33..SIZE).contains(&n));
        assert_eq!(store.slots[0][n - 32..], expected_digest);
        for (index, _) in expected_digest.iter().enumerate() {
            let i = n - 32 + index;
            store.slots[0][i] ^= 1;
            let mut destination = [0xcc; 7];
            assert_eq!(store.read(policy, 13, &mut destination), 0);
            assert_eq!(destination, [0xcc; 7]);
            assert_eq!(store.write(policy, 18, &[1]), 0);
            assert_eq!(store.writes, 1);
            store.slots[0][i] ^= 1;
        }
        // Keep a valid full-length stream but append a different block's digest.
        assert_eq!(store.write(policy, 0, &[b'b'; SIZE]), 1);
        let start = store.slots[0].len() - 32;
        store.slots[0][start..].copy_from_slice(&expected_digest);
        assert_eq!(store.read(policy, 0, &mut [0; SIZE]), 0);
        assert_eq!(store.write(policy, 0, &[1]), 0);
        assert_eq!(store.writes, 2);
    }
}
