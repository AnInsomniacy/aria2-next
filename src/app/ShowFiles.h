/* Copyright (C) 2026 aria2-next contributors. GPL-2.0-or-later. */
#pragma once

#include <string>
#include <string_view>

namespace aria2 {

// What --show-files prints for one .torrent or Metalink document, in aria2's
// layout: a header, the torrent's metadata and an "idx|path/length" table.
// Throws Error(TorrentParse) or Error(MetalinkParse) for malformed content and
// Error(Option) when the content is neither.
std::string showFiles(std::string_view name, std::string_view content);

} // namespace aria2
