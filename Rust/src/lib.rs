//! Stateless SmartDisk block engine. The C host owns transaction boundaries,
//! storage, stored-record checksums and the lifetime of each opaque context.

use std::{ffi::c_void, mem::MaybeUninit, panic::catch_unwind, slice};

#[cfg(test)]
mod tests;
#[cfg(test)]
use tests::{
    sd_fetch_block, sd_policy_available, sd_store_block, sd_store_block as sd_store_original,
};

#[cfg(not(test))]
unsafe extern "C" {
    // The host performs a runtime OS check. All policy numbers are safe to query.
    safe fn sd_policy_available(policy: u32) -> i32;
    fn sd_fetch_block(context: u64, slot: u64, dst: *mut u8, size: usize) -> i32;
    fn sd_store_block(context: u64, slot: u64, src: *const u8, length: usize) -> i32;
    fn sd_store_original(context: u64, slot: u64, src: *const u8, length: usize) -> i32;
}

const DIGEST_BYTES: usize = 32;

unsafe extern "C" {
    #[link_name = "CC_SHA256"]
    fn cc_sha256(input: *const c_void, count: u32, output: *mut u8) -> *mut u8;
}

fn block_digest(block: &[u8]) -> Option<[u8; DIGEST_BYTES]> {
    let mut digest = [0; DIGEST_BYTES];
    let length = u32::try_from(block.len()).ok()?;
    // SAFETY: CommonCrypto reads the supplied length synchronously and
    // writes exactly CC_SHA256_DIGEST_LENGTH bytes to the stack buffer.
    let result = unsafe { cc_sha256(block.as_ptr().cast(), length, digest.as_mut_ptr()) };
    (result == digest.as_mut_ptr()).then_some(digest)
}

#[link(name = "compression")]
unsafe extern "C" {
    fn compression_encode_scratch_buffer_size(algorithm: u32) -> usize;
    fn compression_decode_scratch_buffer_size(algorithm: u32) -> usize;
    fn compression_encode_buffer(
        dst: *mut u8,
        capacity: usize,
        src: *const u8,
        length: usize,
        scratch: *mut c_void,
        algorithm: u32,
    ) -> usize;
    fn compression_decode_buffer(
        dst: *mut u8,
        capacity: usize,
        src: *const u8,
        length: usize,
        scratch: *mut c_void,
        algorithm: u32,
    ) -> usize;
}

// Values come from the macOS SDK's compression.h. Zero selects raw storage.
fn algorithm(policy: u32) -> Option<u32> {
    match policy {
        0 => Some(0),
        1 => Some(0x100),                                     // framed LZ4
        2 => Some(0x801),                                     // LZFSE
        3 => Some(0x702),                                     // LZBITMAP
        4 if sd_policy_available(policy) == 1 => Some(0xE05), // LZMESH
        5 if sd_policy_available(policy) == 1 => Some(0xD05), // LZRAVEN
        _ => None,
    }
}

fn zeroed<T: Default + Copy>(n: usize) -> Option<Vec<T>> {
    let mut buffer = Vec::new();
    buffer.try_reserve_exact(n).ok()?;
    buffer.resize(n, T::default());
    Some(buffer)
}

fn scratch_bytes(codec: u32, writing: bool) -> usize {
    if codec == 0 {
        return 0;
    }
    // SAFETY: Only SDK algorithms selected by algorithm() reach this path.
    // Apple permits serial reuse of the same space for encoding and decoding.
    unsafe {
        let size = compression_decode_scratch_buffer_size(codec).max(DIGEST_BYTES);
        if writing {
            size.max(compression_encode_scratch_buffer_size(codec))
        } else {
            size
        }
    }
}

struct Blocks<'a> {
    context: u64,
    codec: u32,
    scratch: *mut c_void,
    packed: &'a mut [u8],
    check: &'a mut [u8],
}

impl Blocks<'_> {
    fn load(&mut self, slot: u64, plain: &mut [u8]) -> Option<()> {
        let size = self.packed.len();
        // SAFETY: The host lends a live context to this request and writes
        // at most size bytes into the exclusive buffer before returning.
        let count = unsafe { sd_fetch_block(self.context, slot, self.packed.as_mut_ptr(), size) };
        let payload = self.packed.get(..usize::try_from(count).ok()?)?;
        if payload.is_empty() {
            plain.fill(0);
        } else if payload.len() == size {
            plain[..size].copy_from_slice(payload);
        } else {
            // SmartDisk/3 checks the decoded bytes against the original
            // block before exposing a read or merging a partial overwrite.
            if self.codec == 0 || payload.len() <= DIGEST_BYTES {
                return None;
            }
            let (encoded, expected) = payload.split_at(payload.len() - DIGEST_BYTES);
            if !decode(self.codec, self.scratch, encoded, plain)
                || block_digest(&plain[..size])?.as_slice() != expected
            {
                return None;
            }
        }
        Some(())
    }

    fn save(&mut self, slot: u64, data: &[u8]) -> Option<()> {
        let mut payload = data;
        if data[0] == 0 && data[1..] == data[..data.len() - 1] {
            payload = &data[..0]; // discard a sparse block
        } else if self.codec != 0 {
            // SAFETY: All three buffers are distinct, live and sized for this
            // request. The codec consumes them synchronously.
            let n = unsafe {
                compression_encode_buffer(
                    self.packed.as_mut_ptr(),
                    self.packed.len(),
                    data.as_ptr(),
                    data.len(),
                    self.scratch,
                    self.codec,
                )
            };
            // Every block has at least 4096 bytes. Reserve room for the
            // digest and keep full-length records unambiguously raw.
            if n > 0 && n < data.len() - DIGEST_BYTES {
                if !decode(self.codec, self.scratch, &self.packed[..n], self.check)
                    || self.check[..data.len()] != *data
                {
                    // A new encoding is optional. LZMesh can produce a nonempty
                    // stream that its own decoder rejects. Never store that
                    // candidate or drop this write. A partial load has already
                    // verified every byte of the prior block in load().
                    // SAFETY: The host synchronously borrows the original slice.
                    let rc =
                        unsafe { sd_store_original(self.context, slot, data.as_ptr(), data.len()) };
                    return (rc == 1).then_some(());
                }
                self.packed[n..n + DIGEST_BYTES].copy_from_slice(&block_digest(data)?);
                payload = &self.packed[..n + DIGEST_BYTES];
            }
        }
        // SAFETY: The host borrows the bytes only for this call.
        let rc = unsafe { sd_store_block(self.context, slot, payload.as_ptr(), payload.len()) };
        (rc == 1).then_some(())
    }
}

fn decode(codec: u32, scratch: *mut c_void, payload: &[u8], dst: &mut [u8]) -> bool {
    // SAFETY: Both callers pass the request's codec and matching workspace.
    // The spare byte makes a clipped or oversized stream fail the size check.
    let count = unsafe {
        compression_decode_buffer(
            dst.as_mut_ptr(),
            dst.len(),
            payload.as_ptr(),
            payload.len(),
            scratch,
            codec,
        )
    };
    count == dst.len() - 1
}

enum Buffer {
    Read(*mut u8),
    Write(*const u8),
}

type Span = (*mut u8, usize);

struct Reuse {
    workspace: Span,
    packed: Span,
    plain: Span,
    check: Option<Span>,
}

impl Reuse {
    // Reject wrong lengths, wrapping ranges, bad alignment and aliasing
    // before constructing any references or invoking the host.
    fn valid(&self, io: Span, size: usize, bytes: usize, writing: bool) -> bool {
        if self.workspace.1 < bytes.max(16)
            || !self.workspace.0.cast::<u128>().is_aligned()
            || self.packed.1 != size
            || self.plain.1 != size + 1
            || self.check.map(|s| s.1) != writing.then_some(size + 1)
        {
            return false;
        }
        let spans = [
            Some(io),
            Some(self.workspace),
            Some(self.packed),
            Some(self.plain),
            self.check,
        ];
        for (i, &(start, len)) in spans.iter().flatten().enumerate() {
            let Some(end) = start.addr().checked_add(len) else {
                return false;
            };
            if start.is_null() || len > isize::MAX as usize {
                return false;
            }
            for &(previous, count) in spans[..i].iter().flatten() {
                if previous.addr() < end && start.addr() < previous.addr() + count {
                    return false;
                }
            }
        }
        true
    }
}

// SAFETY: The entry points require a live context and the caller owns the
// supplied buffers for this synchronous call. No slice escapes the closure.
unsafe fn transfer(
    context: u64,
    capacity: u64,
    block_size: u64,
    offset: u64,
    request: (Buffer, usize),
    policy: u32,
    reusable: Option<Reuse>,
) -> i32 {
    let result = catch_unwind(move || {
        let (buffer, length) = request;
        let codec = algorithm(policy)?;
        if context == 0
            || !(4096..=131072).contains(&block_size)
            || !block_size.is_power_of_two()
            || capacity == 0
            || !capacity.is_multiple_of(block_size)
            || offset > capacity
            || length as u64 > capacity - offset
            || length > isize::MAX as usize
        {
            return None;
        }
        if length == 0 {
            return Some(());
        }
        let address = match buffer {
            Buffer::Read(dst) => dst,
            Buffer::Write(src) => src.cast_mut(),
        };
        if address.is_null() || address.addr().checked_add(length).is_none() {
            return None;
        }

        let size = block_size as usize;
        let writing = matches!(buffer, Buffer::Write(_));
        let bytes = scratch_bytes(codec, writing);
        let (mut workspace, mut local_packed, mut local_plain, mut local_check);
        let (scratch, packed, plain, check) = if let Some(r) = reusable {
            if !r.valid((address, length), size, bytes, writing) {
                return None;
            }
            // SAFETY: Each scratch slice is initialized, exclusive and correctly
            // sized. The workspace is opaque, aligned and valid for both codecs.
            unsafe {
                let packed = slice::from_raw_parts_mut(r.packed.0, r.packed.1);
                let plain = slice::from_raw_parts_mut(r.plain.0, r.plain.1);
                let check = match r.check {
                    Some((ptr, len)) => slice::from_raw_parts_mut(ptr, len),
                    None => &mut [],
                };
                (r.workspace.0.cast::<c_void>(), packed, plain, check)
            }
        } else {
            // This is the per-request allocation baseline. Both modes run the
            // same transfer loop, Apple codecs and write verification below.
            let partial = !offset.is_multiple_of(block_size) || !length.is_multiple_of(size);
            workspace = zeroed::<u128>(bytes.div_ceil(16))?;
            local_packed = zeroed(if !writing || partial || codec != 0 {
                size
            } else {
                0
            })?;
            local_plain = zeroed(if !writing || partial { size + 1 } else { 0 })?;
            local_check = zeroed(if writing && codec != 0 { size + 1 } else { 0 })?;
            (
                workspace.as_mut_ptr().cast(),
                local_packed.as_mut_slice(),
                local_plain.as_mut_slice(),
                local_check.as_mut_slice(),
            )
        };
        let mut blocks = Blocks {
            context,
            codec,
            scratch,
            packed,
            check,
        };
        let mut done = 0;
        while done < length {
            let position = offset + done as u64;
            let slot = position / block_size;
            let start = (position % block_size) as usize;
            let count = (size - start).min(length - done);
            match buffer {
                Buffer::Read(dst) => {
                    blocks.load(slot, plain)?;
                    // SAFETY: C lends length writable bytes, which may be
                    // uninitialized until this chunk is copied.
                    let out = unsafe {
                        slice::from_raw_parts_mut(dst.add(done).cast::<MaybeUninit<u8>>(), count)
                    };
                    out.write_copy_of_slice(&plain[start..start + count]);
                }
                Buffer::Write(src) => {
                    // SAFETY: C lends length initialized bytes. The chunk
                    // ends at or before the end of that buffer.
                    let input = unsafe { slice::from_raw_parts(src.add(done), count) };
                    if count == size {
                        blocks.save(slot, input)?;
                    } else {
                        blocks.load(slot, plain)?;
                        plain[start..start + count].copy_from_slice(input);
                        blocks.save(slot, &plain[..size])?;
                    }
                }
            }
            done += count;
        }
        Some(())
    });
    i32::from(matches!(result, Ok(Some(()))))
}

/// Returns 1 on success. Discard the entire destination on failure.
///
/// # Safety
/// The host must serialize calls on a live context. For a nonempty read,
/// `dst` must be exclusive and writable for `length` bytes in one allocation.
/// Host callbacks must respect their bounds and retain no borrowed pointers.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sd_image_read(
    context: u64,
    capacity: u64,
    block_size: u64,
    offset: u64,
    dst: *mut u8,
    length: usize,
    policy: u32,
) -> i32 {
    let request = (Buffer::Read(dst), length);
    // SAFETY: The caller upholds the host contract above.
    unsafe { transfer(context, capacity, block_size, offset, request, policy, None) }
}

/// Returns 1 on success. Roll back all updates on failure.
///
/// # Safety
/// The host must serialize calls on a live context. For a nonempty write,
/// `src` must refer to `length` initialized, immutable bytes in one allocation.
/// Host callbacks must respect their bounds and retain no borrowed pointers.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sd_image_write(
    context: u64,
    capacity: u64,
    block_size: u64,
    offset: u64,
    src: *const u8,
    length: usize,
    policy: u32,
) -> i32 {
    let request = (Buffer::Write(src), length);
    // SAFETY: The caller upholds the host contract above.
    unsafe { transfer(context, capacity, block_size, offset, request, policy, None) }
}

/// Reuse buffers provided by the host for a single read.
///
/// # Safety
/// The contract of [`sd_image_read`] applies. All scratch buffers must be
/// live, initialized, exclusive and disjoint. Align the workspace to 16 bytes.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sd_image_read_reuse(
    context: u64,
    capacity: u64,
    block_size: u64,
    offset: u64,
    dst: *mut u8,
    length: usize,
    policy: u32,
    workspace: *mut u8,
    workspace_len: usize,
    packed: *mut u8,
    packed_len: usize,
    plain: *mut u8,
    plain_len: usize,
) -> i32 {
    let request = (Buffer::Read(dst), length);
    let reuse = Reuse {
        workspace: (workspace, workspace_len),
        packed: (packed, packed_len),
        plain: (plain, plain_len),
        check: None,
    };
    // SAFETY: The caller upholds the host contract above.
    unsafe {
        transfer(
            context,
            capacity,
            block_size,
            offset,
            request,
            policy,
            Some(reuse),
        )
    }
}

/// Reuse buffers provided by the host for a single write.
///
/// # Safety
/// The contract of [`sd_image_write`] applies. All scratch buffers must be
/// live, initialized, exclusive and disjoint. Align the workspace to 16 bytes.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sd_image_write_reuse(
    context: u64,
    capacity: u64,
    block_size: u64,
    offset: u64,
    src: *const u8,
    length: usize,
    policy: u32,
    workspace: *mut u8,
    workspace_len: usize,
    packed: *mut u8,
    packed_len: usize,
    plain: *mut u8,
    plain_len: usize,
    check: *mut u8,
    check_len: usize,
) -> i32 {
    let request = (Buffer::Write(src), length);
    let reuse = Reuse {
        workspace: (workspace, workspace_len),
        packed: (packed, packed_len),
        plain: (plain, plain_len),
        check: Some((check, check_len)),
    };
    // SAFETY: The caller upholds the host contract above.
    unsafe {
        transfer(
            context,
            capacity,
            block_size,
            offset,
            request,
            policy,
            Some(reuse),
        )
    }
}
