/* Copyright (C) 2026 aria2-next contributors. GPL-2.0-or-later. */
#include "base/Uri.h"

#include "base/Path.h"
#include "base/Text.h"

#include <curl/curl.h>

#include <memory>

namespace aria2::uri {
namespace {

using Url = std::unique_ptr<CURLU, decltype(&curl_url_cleanup)>;

Url load(std::string_view text)
{
  Url url(curl_url(), curl_url_cleanup);
  if (url &&
      curl_url_set(url.get(), CURLUPART_URL, std::string(text).c_str(),
                   CURLU_NON_SUPPORT_SCHEME | CURLU_URLENCODE) != CURLUE_OK) {
    url.reset();
  }
  return url;
}

std::string get(CURLU* url, CURLUPart part, unsigned flags = 0)
{
  char* value = nullptr;
  if (curl_url_get(url, part, &value, flags) != CURLUE_OK) {
    return {};
  }
  std::string result(value);
  curl_free(value);
  return result;
}

} // namespace

std::optional<Parts> parse(std::string_view text)
{
  const auto url = load(text);
  if (!url) {
    return std::nullopt;
  }
  return Parts{text::lower(get(url.get(), CURLUPART_SCHEME)),
               get(url.get(), CURLUPART_USER),
               get(url.get(), CURLUPART_PASSWORD),
               get(url.get(), CURLUPART_HOST),
               get(url.get(), CURLUPART_PORT, CURLU_DEFAULT_PORT),
               get(url.get(), CURLUPART_PATH),
               get(url.get(), CURLUPART_QUERY)};
}

std::optional<std::string> resolve(std::string_view base,
                                   std::string_view reference)
{
  const auto url = load(base);
  if (!url ||
      curl_url_set(url.get(), CURLUPART_URL, std::string(reference).c_str(),
                   CURLU_NON_SUPPORT_SCHEME | CURLU_URLENCODE) != CURLUE_OK) {
    return std::nullopt;
  }
  return get(url.get(), CURLUPART_URL);
}

bool sameOrigin(std::string_view a, std::string_view b)
{
  const auto left = parse(a);
  const auto right = parse(b);
  return left && right && left->scheme == right->scheme &&
         text::iequals(left->host, right->host) && left->port == right->port;
}

std::string redact(std::string_view text)
{
  const auto url = load(text);
  if (!url) {
    return std::string(text);
  }
  curl_url_set(url.get(), CURLUPART_USER, nullptr, 0);
  curl_url_set(url.get(), CURLUPART_PASSWORD, nullptr, 0);
  curl_url_set(url.get(), CURLUPART_QUERY, nullptr, 0);
  return get(url.get(), CURLUPART_URL);
}

std::string fileName(std::string_view text)
{
  const auto parts = parse(text);
  if (!parts) {
    return {};
  }
  for (const auto& entry : text::split(parts->query, '&')) {
    const auto equals = entry.find('=');
    if (equals != std::string::npos &&
        text::percentDecode(entry.substr(0, equals)) == "filename") {
      auto name = sanitizeFileName(text::percentDecode(text::replaceAll(
                                       entry.substr(equals + 1), "+", " ")),
                                   FileNamePolicy{});
      if (!name.empty()) {
        return name;
      }
    }
  }
  const auto slash = parts->path.rfind('/');
  const auto segment = parts->path.substr(slash + 1);
  auto decoded = text::percentDecode(segment);
  return sanitizeFileName(text::isUtf8(decoded) ? decoded : segment,
                          FileNamePolicy{});
}

namespace {
// "20261125T122948Z", the basic ISO 8601 form SigV4 uses.
std::optional<std::chrono::system_clock::time_point>
basicTimestamp(std::string_view text)
{
  if (text.size() != 16 || text[8] != 'T' || text[15] != 'Z') {
    return std::nullopt;
  }
  const auto field = [text](size_t at, size_t length) {
    return text::toInt(text.substr(at, length));
  };
  const auto year = field(0, 4), month = field(4, 2), day = field(6, 2);
  const auto hour = field(9, 2), minute = field(11, 2), second = field(13, 2);
  if (!year || !month || !day || !hour || !minute || !second) {
    return std::nullopt;
  }
  const std::chrono::year_month_day date{
      std::chrono::year(static_cast<int>(*year)),
      std::chrono::month(static_cast<unsigned>(*month)),
      std::chrono::day(static_cast<unsigned>(*day))};
  if (!date.ok() || *hour > 23 || *minute > 59 || *second > 60) {
    return std::nullopt;
  }
  return std::chrono::sys_days(date) + std::chrono::hours(*hour) +
         std::chrono::minutes(*minute) + std::chrono::seconds(*second);
}
} // namespace

std::optional<std::chrono::system_clock::time_point>
signedUntil(std::string_view url)
{
  const auto parts = parse(url);
  if (!parts || parts->query.empty()) {
    return std::nullopt;
  }
  std::optional<std::string> amzDate, amzExpires, googDate, googExpires,
      expires;
  for (const auto& entry : text::split(parts->query, '&')) {
    const auto equals = entry.find('=');
    if (equals == std::string::npos) {
      continue;
    }
    const auto name = text::percentDecode(entry.substr(0, equals));
    auto value = text::percentDecode(entry.substr(equals + 1));
    if (text::iequals(name, "X-Amz-Date")) {
      amzDate = std::move(value);
    }
    else if (text::iequals(name, "X-Amz-Expires")) {
      amzExpires = std::move(value);
    }
    else if (text::iequals(name, "X-Goog-Date")) {
      googDate = std::move(value);
    }
    else if (text::iequals(name, "X-Goog-Expires")) {
      googExpires = std::move(value);
    }
    else if (name == "Expires") {
      expires = std::move(value);
    }
  }
  const auto relative = [](const std::optional<std::string>& date,
                           const std::optional<std::string>& seconds)
      -> std::optional<std::chrono::system_clock::time_point> {
    if (!date || !seconds) {
      return std::nullopt;
    }
    const auto start = basicTimestamp(*date);
    const auto lifetime = text::toInt(*seconds);
    if (!start || !lifetime) {
      return std::nullopt;
    }
    return *start + std::chrono::seconds(*lifetime);
  };
  if (auto until = relative(amzDate, amzExpires)) {
    return until;
  }
  if (auto until = relative(googDate, googExpires)) {
    return until;
  }
  // Epoch seconds; other uses of an `Expires` parameter are not timestamps.
  if (const auto epoch = expires ? text::toInt(*expires) : std::nullopt;
      epoch && *epoch > 1'000'000'000) {
    return std::chrono::system_clock::time_point(std::chrono::seconds(*epoch));
  }
  return std::nullopt;
}

bool isThunder(std::string_view link)
{
  return text::istartsWith(text::trim(link), "thunder://");
}

std::optional<std::string> unwrapThunder(std::string_view link)
{
  if (!isThunder(link)) {
    return std::nullopt;
  }
  auto payload = std::string(text::trim(link).substr(10));
  // Pages append a slash and escape the padding; neither is Base64 here, as
  // an encoded "ZZ" never ends in '/'.
  if (payload.find('%') != std::string::npos) {
    payload = text::percentDecode(payload);
  }
  while (!payload.empty() && payload.back() == '/') {
    payload.pop_back();
  }
  const auto decoded = text::base64Decode(payload);
  if (!decoded || decoded->size() <= 4 || !decoded->starts_with("AA") ||
      !decoded->ends_with("ZZ")) {
    return std::nullopt;
  }
  static constexpr char digits[] = "0123456789ABCDEF";
  std::string result;
  for (const char ch :
       text::trim(std::string_view(*decoded).substr(2, decoded->size() - 4))) {
    const auto c = static_cast<unsigned char>(ch);
    if (c > 0x20 && c < 0x7f) {
      result += ch;
    }
    else {
      result += '%';
      result += digits[c >> 4];
      result += digits[c & 0xf];
    }
  }
  if (result.empty()) {
    return std::nullopt;
  }
  return result;
}

} // namespace aria2::uri
