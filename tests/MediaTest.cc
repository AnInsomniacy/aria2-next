/* Copyright (C) 2026 aria2-next contributors. GPL-2.0-or-later. */
#include "media/MediaError.h"
#include "media/MediaInput.h"
#include "media/MediaRequestContext.h"
#include "media/MediaTask.h"
#include "media/MuxInput.h"
#include "options/Options.h"

#include <doctest/doctest.h>

extern "C" {
#include <libavcodec/codec_par.h>
#include <libavcodec/defs.h>
#include <libavutil/channel_layout.h>
#include <libavutil/mem.h>
}

#include <cstring>
#include <memory>
#include <vector>

using namespace aria2;

TEST_CASE("media is recognised by option, path or content type")
{
  Options options;
  CHECK(media::MediaTask::handles("https://cdn/live/Index.M3U8?token=1",
                                  options));
  CHECK(media::MediaTask::handles("https://cdn/vod/manifest.mpd", options));
  CHECK_FALSE(media::MediaTask::handles("https://cdn/video.mp4", options));
  options.set("media", "hls");
  CHECK(media::MediaTask::handles("https://cdn/manifest", options));
  options.set("media", "file");
  CHECK_FALSE(media::MediaTask::handles("https://cdn/index.m3u8", options));
  CHECK(media::MediaTask::manifestType("application/vnd.apple.mpegurl"));
  CHECK(media::MediaTask::manifestType("Application/X-MpegURL; charset=utf-8"));
  CHECK(media::MediaTask::manifestType("application/dash+xml"));
  CHECK_FALSE(media::MediaTask::manifestType("video/mp2t"));
}

TEST_CASE("request contexts are scoped to distinct origins")
{
  const auto contexts = media::parseRequestContexts(
      R"([{"url":"https://a.example/x","headers":[{"name":"X-Token","value":"1"},{"name":"Cookie","value":"c=1"}]}])");
  REQUIRE(contexts.size() == 1);
  CHECK(contexts[0].headers.at("x-token") == "1");
  CHECK(contexts[0].headers.at("cookie") == "c=1");
  const auto rejected = [](const char* payload) {
    CHECK_THROWS_AS(media::parseRequestContexts(payload), media::Failure);
  };
  rejected(
      R"([{"url":"https://a.example/","headers":[]},{"url":"https://a.example/b","headers":[]}])");
  rejected(
      R"([{"url":"https://a.example/","headers":[{"name":"Host","value":"x"}]}])");
  rejected(
      R"([{"url":"https://a.example/","headers":[{"name":"X","value":"a\nb"}]}])");
  rejected(R"([{"url":"file:///etc/passwd","headers":[]}])");
  rejected(R"({"url":"https://a.example/"})");
  CHECK(media::parseRequestContexts("").empty());
}

TEST_CASE("captured input plans are validated")
{
  const auto plan = media::parseInputPlan(
      R"({"manifests":[{"url":"https://a/m.m3u8","content":"#EXTM3U"}],)"
      R"("tracks":[{"id":"v","type":"video","urls":["https://a/1.ts"],"offsetMs":20}],)"
      R"("keys":[{"url":"https://a/key","key":"00112233445566778899aabbccddeeff","iv":""}]})");
  CHECK(plan.manifests.at("https://a/m.m3u8") == "#EXTM3U");
  REQUIRE(plan.tracks.size() == 1);
  CHECK(plan.tracks[0].offsetMs == 20);
  CHECK(plan.keys.size() == 1);
  CHECK_THROWS_AS(
      media::parseInputPlan(
          R"({"manifests":[],"tracks":[],"keys":[{"url":"","key":"zz","iv":""}]})"),
      media::Failure);
  CHECK_THROWS_AS(
      media::parseInputPlan(
          R"({"manifests":[],"tracks":[{"id":"v","type":"image","urls":["https://a"]}],"keys":[]})"),
      media::Failure);
}

namespace {
using Parameters =
    std::unique_ptr<AVCodecParameters, void (*)(AVCodecParameters*)>;

Parameters codec(AVMediaType type, AVCodecID id, std::vector<uint8_t> extradata)
{
  Parameters p(avcodec_parameters_alloc(),
               [](AVCodecParameters* q) { avcodec_parameters_free(&q); });
  p->codec_type = type;
  p->codec_id = id;
  if (!extradata.empty()) {
    p->extradata = static_cast<uint8_t*>(
        av_mallocz(extradata.size() + AV_INPUT_BUFFER_PADDING_SIZE));
    std::memcpy(p->extradata, extradata.data(), extradata.size());
    p->extradata_size = static_cast<int>(extradata.size());
  }
  return p;
}
} // namespace

TEST_CASE("periods continue a track across parameter-set changes")
{
  using media::muxing::continuesCodec;
  auto main =
      codec(AVMEDIA_TYPE_VIDEO, AV_CODEC_ID_H264, {0, 0, 0, 1, 0x67, 1});
  main->width = 1920;
  main->height = 1080;
  auto ad = codec(AVMEDIA_TYPE_VIDEO, AV_CODEC_ID_H264, {0, 0, 0, 1, 0x67, 2});
  ad->width = 1280;
  ad->height = 720;
  // Annex B (MPEG-TS) carries its parameter sets in-band.
  CHECK(continuesCodec(main.get(), ad.get()));
  // avcC keeps them out of band: changed sets cannot follow.
  auto boxed = codec(AVMEDIA_TYPE_VIDEO, AV_CODEC_ID_H264, {1, 0x64, 0, 0x28});
  auto reboxed =
      codec(AVMEDIA_TYPE_VIDEO, AV_CODEC_ID_H264, {1, 0x4d, 0, 0x1f});
  CHECK_FALSE(continuesCodec(boxed.get(), reboxed.get()));
  CHECK(continuesCodec(boxed.get(), boxed.get()));
  // An output written as avcC (Matroska rewrites it) still takes Annex B.
  CHECK(continuesCodec(boxed.get(), ad.get()));
  // Another codec never continues the track.
  auto hevc = codec(AVMEDIA_TYPE_VIDEO, AV_CODEC_ID_HEVC, {});
  CHECK_FALSE(continuesCodec(main.get(), hevc.get()));

  auto aac = codec(AVMEDIA_TYPE_AUDIO, AV_CODEC_ID_AAC, {0x12, 0x10});
  aac->sample_rate = 44100;
  av_channel_layout_default(&aac->ch_layout, 2);
  auto other =
      codec(AVMEDIA_TYPE_AUDIO, AV_CODEC_ID_AAC, {0x12, 0x10, 0x56, 0xe5});
  other->sample_rate = 44100;
  av_channel_layout_default(&other->ch_layout, 2);
  CHECK(continuesCodec(aac.get(), other.get()));
  other->sample_rate = 48000;
  CHECK_FALSE(continuesCodec(aac.get(), other.get()));
  // HE-AAC (object type 5) after AAC-LC (2) changes the decoder.
  auto he = codec(AVMEDIA_TYPE_AUDIO, AV_CODEC_ID_AAC, {0x2a, 0x10});
  he->sample_rate = 44100;
  av_channel_layout_default(&he->ch_layout, 2);
  CHECK_FALSE(continuesCodec(aac.get(), he.get()));
  // ADTS from MPEG-TS has no AudioSpecificConfig to compare.
  auto adts = codec(AVMEDIA_TYPE_AUDIO, AV_CODEC_ID_AAC, {});
  adts->sample_rate = 44100;
  av_channel_layout_default(&adts->ch_layout, 2);
  CHECK(continuesCodec(aac.get(), adts.get()));
}
