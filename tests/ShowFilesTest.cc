/* Copyright (C) 2026 aria2-next contributors. GPL-2.0-or-later. */
#include "app/ShowFiles.h"
#include "base/Error.h"

#include <doctest/doctest.h>

#include <string>

using namespace aria2;

namespace {
// A two-file v1 torrent: 300 bytes in one 16 KiB piece.
std::string twoFileTorrent()
{
  return "d8:announce17:http://t.test/"
         "ann7:comment5:hello4:infod5:filesld6:length"
         "i100e4:pathl5:a.bineed6:lengthi1200e4:pathl3:sub5:b.bineee4:name3:dir"
         "12:piece lengthi16384e6:pieces20:" +
         std::string(20, 'x') + "ee";
}
} // namespace

TEST_CASE("--show-files lists a torrent's metadata and files")
{
  const auto out = showFiles("t.torrent", twoFileTorrent());
  CHECK(out.find(">>> Printing the contents of file 't.torrent'...") == 0);
  CHECK(out.find("Comment: hello\n") != std::string::npos);
  CHECK(out.find("Mode: multi\n") != std::string::npos);
  CHECK(out.find(" http://t.test/ann\n") != std::string::npos);
  CHECK(out.find("Total Length: 1.3KiB (1,300)\n") != std::string::npos);
  CHECK(out.find("Name: dir\n") != std::string::npos);
  CHECK(out.find("Magnet URI: magnet:?xt=urn:btih:") != std::string::npos);
  CHECK(out.find("  1|./dir/a.bin\n   |100B (100)\n") != std::string::npos);
  CHECK(out.find("  2|./dir/sub/b.bin\n   |1.2KiB (1,200)\n") !=
        std::string::npos);
}

TEST_CASE("--show-files lists a Metalink's files")
{
  const auto out =
      showFiles("f.meta4", R"(<?xml version="1.0" encoding="UTF-8"?>
<metalink xmlns="urn:ietf:params:xml:ns:metalink">
  <file name="pkg.tar"><size>2048</size><url>http://m.test/pkg.tar</url></file>
</metalink>)");
  CHECK(out.find("  1|./pkg.tar\n   |2.0KiB (2,048)\n") != std::string::npos);
}

TEST_CASE("--show-files rejects other content")
{
  CHECK_THROWS_AS(showFiles("page.html", "<html></html>"), Error);
}
