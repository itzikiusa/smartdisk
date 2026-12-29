#ifndef SMARTDISK_ENGINE_ABI_H
#define SMARTDISK_ENGINE_ABI_H

#include "SmartBlocksABI.h"

// Compile against the generated ABI. The build also refreshes this header
// when the static library changes so incremental SwiftPM builds relink it.
#if defined(SD_RUST_ENGINE)
#include "../../.build/rust/revision.h"
#elif __has_include("../../.build/blood/smartblocks.h")
#include "../../.build/blood/smartblocks.h"
#else
#error Run scripts/build-blood.sh before compiling the SmartDisk image store.
#endif

#endif
