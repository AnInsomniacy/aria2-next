/* Copyright (C) 2026 aria2-next contributors. GPL-2.0-or-later. */
#include "app/ShowFiles.h"

#include "base/Error.h"
#include "base/Path.h"
#include "base/Text.h"
#include "bt/Metainfo.h"
#include "http/Metalink.h"

#include <libtorrent/torrent_info.hpp>
#include <spdlog/fmt/chrono.h>
#include <spdlog/fmt/fmt.h>

#include <chrono>
#include <cstdint>
#include <string>
#include <vector>

namespace aria2 {

namespace {

constexpr std::string_view rule = "---+----------------------------------------"
                                  "-----------------------------------\n";

struct Entry {
  std::string path;
  int64_t length = -1; // unknown
};

// 1234567 -> "1,234,567", the exact count next to the abbreviated size.
std::string grouped(int64_t value)
{
  auto digits = std::to_string(value);
  for (auto at = static_cast<int>(digits.size()) - 3; at > 0; at -= 3) {
    digits.insert(static_cast<size_t>(at), 1, ',');
  }
  return digits;
}

std::string sizeText(int64_t bytes)
{
  return fmt::format("{} ({})", text::formatSize(bytes), grouped(bytes));
}

void appendTable(std::string& out, const std::vector<Entry>& entries)
{
  out += "Files:\nidx|path/length\n";
  out += "===+================================================================="
         "==========\n";
  int index = 0;
  for (const auto& entry : entries) {
    out += fmt::format("{:>3}|./{}\n", ++index, entry.path);
    out += fmt::format("   |{}\n", entry.length < 0 ? std::string("unknown")
                                                    : sizeText(entry.length));
    out += rule;
  }
}

std::string torrentListing(std::string_view content)
{
  const auto params = bt::parseTorrent(content);
  const auto& info = *params.ti;
  const auto& layout = info.layout();
  std::string out = "*** BitTorrent File Information ***\n";
  if (!params.comment.empty()) {
    out += fmt::format("Comment: {}\n", params.comment);
  }
  if (params.creation_date > 0) {
    out += fmt::format(
        "Creation Date: {:%Y-%m-%d %H:%M:%S} UTC\n",
        std::chrono::sys_seconds(std::chrono::seconds(params.creation_date)));
  }
  out += fmt::format("Mode: {}\n", layout.num_files() > 1 ? "multi" : "single");
  if (!params.trackers.empty()) {
    out += "Announce:\n";
    for (const auto& tracker : params.trackers) {
      out += fmt::format(" {}\n", tracker);
    }
  }
  out += fmt::format("Info Hash: {}\n", bt::hashText(params.info_hashes));
  out +=
      fmt::format("Piece Length: {}\n", text::formatSize(info.piece_length()));
  out += fmt::format("The Number of Pieces: {}\n", info.num_pieces());
  out += fmt::format("Total Length: {}\n", sizeText(info.total_size()));
  out += fmt::format("Name: {}\n", info.name());
  out += fmt::format("Magnet URI: {}\n", bt::magnetLink(params));
  std::vector<Entry> entries;
  for (const auto index : layout.file_range()) {
    // Pad files keep piece alignment; they are not part of the content.
    if (!layout.pad_file_at(index)) {
      entries.push_back(
          {toUtf8(toPath(layout.file_path(index))), layout.file_size(index)});
    }
  }
  appendTable(out, entries);
  return out;
}

std::string metalinkListing(std::string_view content)
{
  std::vector<Entry> entries;
  for (const auto& file : http::parseMetalink(content)) {
    entries.push_back({file.name, file.size});
  }
  std::string out;
  appendTable(out, entries);
  return out;
}

} // namespace

std::string showFiles(std::string_view name, std::string_view content)
{
  auto out = fmt::format(">>> Printing the contents of file '{}'...\n", name);
  if (bt::looksLikeTorrent(content)) {
    return out + torrentListing(content);
  }
  if (http::isMetalink(name, {}) ||
      content.find("<metalink") != std::string_view::npos) {
    return out + metalinkListing(content);
  }
  fail(ErrorCode::Option, "{} is neither a .torrent nor a Metalink file", name);
}

} // namespace aria2
