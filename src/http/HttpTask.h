/* Copyright (C) 2026 aria2-next contributors. GPL-2.0-or-later. */
#pragma once

#include "core/Task.h"
#include "http/Metalink.h"
#include "http/SegmentPlanner.h"

#include <boost/asio/steady_timer.hpp>

#include <array>
#include <chrono>
#include <map>
#include <memory>
#include <optional>
#include <string>
#include <vector>

namespace aria2 {
class Output;
struct TransferRecord;
}

namespace aria2::http {

class Worker;

// An HTTP, HTTPS or SFTP download over one or more mirror URIs. See
// engine/DESIGN.md for the scheduling model.
class HttpTask final : public Task {
public:
  HttpTask(Engine& engine, Gid gid, std::shared_ptr<Options> options,
           std::vector<std::string> uris);
  ~HttpTask() override;

  void start() override;
  void stop(bool force, std::function<void()> done) override;

  int64_t totalLength() const override;
  int64_t completedLength() const override;
  int64_t downloadSpeed() const override;
  int connections() const override;
  std::vector<TaskFile> files() const override;
  void status(boost::json::object& out, const StatusKeys& keys) const override;
  std::vector<std::string> sessionUris() const override;
  void checkpoint() override;
  std::string stopProgress() const override;
  void loadProgress() override;
  void discardState() override;
  void optionChanged(std::string_view name) override;
  std::optional<Moves> relocation(const std::string& dir) const override;
  void relocated(const std::string& dir) override;
  bool changeUris(int fileIndex, const std::vector<std::string>& remove,
                  const std::vector<std::string>& add, int position) override;

  // A Metalink's declared size, which mirrors must match, and piece hashes
  // that let a corrupt download be repaired instead of failed.
  void setMetalink(int64_t size, PieceHashes pieces);

  const std::string& path() const { return path_; }
  const std::string& contentType() const { return contentType_; }

private:
  friend class Worker;

  struct Source {
    std::string uri;
    std::string redirect;    // last validated redirect destination
    bool refreshing = false; // the destination expired; asking the URI again
    std::string host;
    int active = 0;
    int notFound = 0;
    int rateLimited = 0; // consecutive stalled overload windows (429/503/567)
    std::optional<Clock::time_point> lastOverloadAt{};
    int failures = 0;            // consecutive, reset by a valid response
    Clock::time_point readyAt{}; // backing off until
    bool dead = false;
    // A pre-signed URI accepts requests until this time (uri::signedUntil);
    // once one is refused after it, no new request is sent (rayburst#850).
    std::optional<std::chrono::system_clock::time_point> signedUntil;
    bool expired = false;
    // Refused one more connection while others delivered: a replacement for
    // a running connection would be refused too.
    bool refusesMore = false;
    // Dual-stack hosts: connections are spread over IPv4 and IPv6 until one
    // proves slower or unusable (a broken route, or a destination that only
    // authorizes one family). Index 0 is IPv4, 1 is IPv6.
    struct Family {
      bool worked = false;
      bool failed = false;
      bool forced = false; // a connection was made to use it
      double speed = 0; // average bytes per second of one connection
    };
    std::array<Family, 2> families{};
    bool familyMoved = false; // see leaveSlowFamily()
    bool used = false;
    // The validators this mirror answered with; one mirror's are meaningless
    // to another.
    std::string etag;
    std::string lastModified;
  };

  // A connection position: workers come and go, a slot keeps its failure
  // count so a persistently failing connection stops retrying.
  struct Slot {
    std::shared_ptr<Worker> worker;
    int failures = 0;
    Clock::time_point readyAt{};
  };

  enum class Phase {
    Idle,
    Probing,
    Opening,
    Running,
    Restarting,
    Finishing,
    Stopping,
    Done
  };

  void launch();
  void restartWhenQuiet();
  // `avoid` is the address family of a slow copy of the same range.
  void startWorker(int id, size_t slot, size_t source, int64_t begin,
                   int64_t requestEnd, int avoid = 0);
  std::optional<size_t> pickSource();
  int familyFor(const Source& source, int avoid) const;
  // The family whose connections are several times faster, or 0.
  static int fasterFamily(const Source& source);
  void leaveSlowFamily();
  // A first response compressed with Content-Encoding that is to be decoded.
  bool compressedBody(const Worker& worker) const;
  bool blameFamily(Worker& worker, Source& source, int code);
  void measureFamilies();
  void accept(Worker& worker);
  size_t receive(Worker& worker, const char* data, size_t size);
  void finished(Worker& worker, int curlCode);
  void failedResponse(Worker& worker, int curlCode);
  bool rangesIgnored(Worker& worker);
  bool tagRotated(const Worker& worker, int64_t total);
  bool dropMirror(Worker& worker, const std::string& why);
  std::pair<std::string, std::string> validators(const Source& source) const;
  void reset();
  void retireWorker(Worker& worker);
  void slotFailed(size_t slot, ErrorCode code, std::string message,
                  Clock::duration wait = {});
  void cancelWorker(int id);
  void flush(Worker& worker);
  void write(int64_t offset, std::string data);
  void written(int64_t offset, size_t size, std::error_code error);
  void openOutput(bool truncate);
  // Where the bytes are: the final path plus --incomplete-suffix while this
  // task's own file is unfinished.
  std::string diskPath() const { return path_ + suffix_; }
  std::string relocatedPath(const std::string& dir) const;
  // The suffix a stored record's file carries, or nullopt when it is gone.
  std::optional<std::string> storedSuffix(const std::string& path) const;
  // With --continue, takes over the record of the unfinished file an earlier
  // task left at `path`, when that file is still there.
  bool holds(const TransferRecord& record) const;
  bool trusted(const TransferRecord& record) const;
  std::optional<TransferRecord> claimRecord(const std::string& path);
  // This task's record, or the one it claims as a retry naming the file.
  std::optional<TransferRecord> storedRecord();
  // Gives the finished file its final name.
  bool publish();
  void outputReady(std::error_code error);
  bool decidePath(Worker& worker);
  void changed(const std::string& why);
  void handOverToMedia();
  void abort(ErrorCode code, std::string message);
  void tryFinish();
  void verifyAndComplete();
  void checkPieces(std::string failure);
  void repair(const std::vector<size_t>& bad);
  void succeed();
  int configuredConnections() const; // split and max-connection-per-server
  // A single-source download shares its server's connections with the other
  // downloads from it (HostPool); mirrors back off individually instead.
  bool pooled() const { return sources_.size() == 1; }
  std::string hostKey() const;
  void syncHost();
  void leaveHost();
  int allowedConnections() const;
  // Cancels connections beyond the allowance; their ranges return to others.
  void shedConnections();
  void recycleSlow(Clock::time_point now, int64_t tickBytes);
  // Pre-signed links (rayburst#850): past their lifetime, after a refusal.
  bool linkExpired(const Source& source) const;
  std::string expiryText(const Source& source) const;
  // Nothing runs and the expired link accepts no request: fail with a message
  // that asks for a new link.
  void failExpired();
  void tick();
  void scheduleTick();
  void quiesce();
  bool parallel() const;
  int connectionTarget() const;

  std::vector<Source> sources_;
  std::vector<Slot> slots_;
  std::map<int, std::shared_ptr<Worker>> workers_;
  int nextWorkerId_ = 0;
  SegmentPlanner planner_;
  RangeSet persisted_;
  std::shared_ptr<Output> output_;
  // Data that arrived before the output was open, keyed by offset.
  std::vector<std::pair<int64_t, std::string>> held_;
  std::string path_;
  std::string etag_;
  std::string lastModified_;
  std::string contentType_;
  int64_t remoteTime_ = -1;
  bool owned_ = false;  // the output file belongs to this task
  std::string suffix_;  // on the unfinished file; see diskPath()
  bool ranged_ = true;  // the server honours byte ranges
  bool single_ = false; // one connection only
  // A ranged answer carried more than the length it announced: ask for
  // whole responses from then on.
  bool rangesDistrusted_ = false;
  // The server sends a new entity tag with every response for the same
  // bytes, so ranges are validated by modification date only.
  bool tagsRotate_ = false;
  int restarts_ = 0;
  int64_t declared_ = -1; // the length a Metalink promised
  PieceHashes pieces_;
  // Per piece, a bit for each mirror (below 64) that delivered some of it.
  std::vector<uint64_t> pieceSources_;
  int repairs_ = 0;
  Phase phase_ = Phase::Idle;
  bool succeeded_ = false;
  ErrorCode lastError_ = ErrorCode::Network;
  std::string lastMessage_;
  size_t pendingWrites_ = 0;
  int64_t unflushed_ = 0;
  mutable SpeedMeter speed_;
  // Replacing connections that fell far behind; see recycleSlow().
  double longRate_ = 0; // task bytes per second, smoothed over ~30 s
  Clock::time_point recycleAfter_{};
  int recycleStrikes_ = 0; // replacements in a row that were no faster
  struct Recycled {
    size_t slot = 0;
    double speed = 0; // of the connection that was replaced
  };
  std::optional<Recycled> recycled_;
  RateLimit limit_;
  boost::asio::steady_timer ticker_;
  std::function<void()> stopped_;
  bool tickScheduled_ = false;
};

} // namespace aria2::http
