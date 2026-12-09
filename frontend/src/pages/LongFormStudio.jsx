
import { useEffect, useMemo, useState } from "react";
import {
  Film,
  Search,
  CalendarDays,
  Play,
  Pause,
  Clock3,
  Eye,
  Zap,
  Plus,
  Check,
  X,
  ChevronUp,
  ChevronDown,
  Trash2,
  Download,
  RefreshCw,
  MonitorPlay,
  Layers3,
  AlertCircle,
} from "lucide-react";
import "./LongFormStudio.css";

function formatDuration(seconds = 0) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;

  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }

  return `${minutes}:${String(secs).padStart(2, "0")}`;
}

function formatNumber(value = 0) {
  return new Intl.NumberFormat("en-US").format(Number(value) || 0);
}

export default function LongFormStudio({ API }) {
  const [streamers, setStreamers] = useState([]);
  const [streamerId, setStreamerId] = useState("");
  const [clips, setClips] = useState([]);
  const [selectedIds, setSelectedIds] = useState([]);

  const [fromDate, setFromDate] = useState("");
  const [toDate, setToDate] = useState("");
  const [platform, setPlatform] = useState("");

  const [search, setSearch] = useState("");
  const [loadingStreamers, setLoadingStreamers] = useState(true);
  const [loadingClips, setLoadingClips] = useState(false);
  const [rendering, setRendering] = useState(false);

  const [job, setJob] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function apiRequest(url, options = {}) {
    const response = await fetch(url, {
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
    });

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(
        data.detail || data.message || "Something went wrong."
      );
    }

    return data;
  }

  async function loadStreamers() {
    setLoadingStreamers(true);
    setError("");

    try {
      const data = await apiRequest(`${API}/longform/streamers`);
      const items = data.items || [];

      setStreamers(items);

      if (items.length > 0) {
        setStreamerId((current) =>
          current && items.some((item) => String(item.id) === current)
            ? current
            : String(items[0].id)
        );
      }
    } catch (err) {
      setError(err.message || "Could not load streamers.");
    } finally {
      setLoadingStreamers(false);
    }
  }

  async function loadClips() {
    if (!streamerId) {
      setClips([]);
      return;
    }

    setLoadingClips(true);
    setError("");
    setNotice("");
    setSelectedIds([]);

    try {
      const params = new URLSearchParams();

      if (fromDate) {
        params.set("from_date", `${fromDate}T00:00:00`);
      }

      if (toDate) {
        params.set("to_date", `${toDate}T23:59:59`);
      }

      if (platform) {
        params.set("platform", platform);
      }

      params.set("limit", "500");

      const data = await apiRequest(
        `${API}/longform/clips/${streamerId}?${params.toString()}`
      );

      setClips(data.items || []);

      if (!data.items?.length) {
        setNotice("No clips found for these filters.");
      }
    } catch (err) {
      setError(err.message || "Could not load clips.");
    } finally {
      setLoadingClips(false);
    }
  }

  useEffect(() => {
    loadStreamers();
  }, []);

  useEffect(() => {
    setClips([]);
    setSelectedIds([]);
    setJob(null);

    if (streamerId) {
      loadClips();
    }
  }, [streamerId]);

  useEffect(() => {
    if (!job?.job_id || !["queued", "processing"].includes(job.status)) {
      return;
    }

    let active = true;

    const pollJob = async () => {
      try {
        const data = await apiRequest(
          `${API}/longform/jobs/${job.job_id}`
        );

        if (active) {
          setJob(data);

          if (data.status === "completed") {
            setRendering(false);
            setNotice("Your long-form video is ready.");
          }

          if (data.status === "failed") {
            setRendering(false);
            setError(data.message || "Rendering failed.");
          }
        }
      } catch (err) {
        if (active) {
          setError(err.message || "Could not check render progress.");
        }
      }
    };

    pollJob();
    const timer = setInterval(pollJob, 2500);

    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [job?.job_id, job?.status]);

  const selectedClips = useMemo(
    () =>
      selectedIds
        .map((id) => clips.find((clip) => clip.id === id))
        .filter(Boolean),
    [selectedIds, clips]
  );

  const visibleClips = useMemo(() => {
    const term = search.trim().toLowerCase();

    if (!term) return clips;

    return clips.filter(
      (clip) =>
        (clip.title || "").toLowerCase().includes(term) ||
        (clip.creator || "").toLowerCase().includes(term) ||
        (clip.platform || "").toLowerCase().includes(term)
    );
  }, [clips, search]);

  const totalDuration = selectedClips.reduce(
    (total, clip) => total + (Number(clip.duration) || 0),
    0
  );

  const selectedStreamer = streamers.find(
    (item) => String(item.id) === streamerId
  );

  function toggleClip(clipId) {
    setSelectedIds((current) =>
      current.includes(clipId)
        ? current.filter((id) => id !== clipId)
        : [...current, clipId]
    );
  }

  function moveClip(index, direction) {
    setSelectedIds((current) => {
      const next = [...current];
      const target = index + direction;

      if (target < 0 || target >= next.length) return current;

      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
  }

  function removeClip(clipId) {
    setSelectedIds((current) => current.filter((id) => id !== clipId));
  }

  async function startRender() {
    if (!streamerId || selectedIds.length === 0) {
      setError("Select a streamer and at least one clip first.");
      return;
    }

    setRendering(true);
    setError("");
    setNotice("");
    setJob(null);

    try {
      const data = await apiRequest(`${API}/longform/render`, {
        method: "POST",
        body: JSON.stringify({
          streamer_id: Number(streamerId),
          clip_ids: selectedIds,
        }),
      });

      setJob({
        job_id: data.job_id,
        status: data.status || "queued",
        progress: 0,
        message: data.message || "Render queued.",
      });
    } catch (err) {
      setRendering(false);
      setError(err.message || "Could not start rendering.");
    }
  }

  const isBusy =
    rendering || ["queued", "processing"].includes(job?.status);

  return (
    <section className="lf-page">
      <div className="lf-heading">
        <div>
          <div className="lf-eyebrow">
            <Film size={14} />
            VIDEO PRODUCTION WORKSPACE
          </div>
          <h1>
            Long-Form <span>Studio.</span>
          </h1>
          <p>
            Curate streamer highlights and turn them into horizontal videos.
          </p>
        </div>

        <div className="lf-output-tag">
          <MonitorPlay size={17} />
          <span>1920 × 1080</span>
          <i />
          <span>30 FPS</span>
        </div>
      </div>

      {error && (
        <div className="lf-alert lf-alert-error">
          <AlertCircle size={17} />
          <span>{error}</span>
          <button onClick={() => setError("")}>
            <X size={16} />
          </button>
        </div>
      )}

      {notice && (
        <div className="lf-alert lf-alert-success">
          <Check size={17} />
          <span>{notice}</span>
          <button onClick={() => setNotice("")}>
            <X size={16} />
          </button>
        </div>
      )}

      <div className="lf-toolbar">
        <div className="lf-field lf-streamer-field">
          <label>SELECT STREAMER</label>
          <select
            value={streamerId}
            onChange={(event) => setStreamerId(event.target.value)}
            disabled={loadingStreamers || isBusy}
          >
            <option value="">
              {loadingStreamers ? "Loading streamers..." : "Choose streamer"}
            </option>
            {streamers.map((streamer) => (
              <option key={streamer.id} value={streamer.id}>
                {streamer.name}
              </option>
            ))}
          </select>
        </div>

        <div className="lf-field">
          <label>PLATFORM</label>
          <select
            value={platform}
            onChange={(event) => setPlatform(event.target.value)}
            disabled={isBusy}
          >
            <option value="">All platforms</option>
            <option value="twitch">Twitch</option>
            <option value="youtube">YouTube</option>
            <option value="kick">Kick</option>
          </select>
        </div>

        <div className="lf-field">
          <label>FROM DATE</label>
          <div className="lf-date-input">
            <CalendarDays size={15} />
            <input
              type="date"
              value={fromDate}
              onChange={(event) => setFromDate(event.target.value)}
              disabled={isBusy}
            />
          </div>
        </div>

        <div className="lf-field">
          <label>TO DATE</label>
          <div className="lf-date-input">
            <CalendarDays size={15} />
            <input
              type="date"
              value={toDate}
              onChange={(event) => setToDate(event.target.value)}
              disabled={isBusy}
            />
          </div>
        </div>

        <button
          className="lf-filter-button"
          onClick={loadClips}
          disabled={!streamerId || loadingClips || isBusy}
        >
          <RefreshCw size={15} className={loadingClips ? "lf-spin" : ""} />
          Apply
        </button>
      </div>

      <div className="lf-stats">
        <div className="lf-stat-card">
          <div className="lf-stat-icon"><Layers3 size={18} /></div>
          <div>
            <span>AVAILABLE CLIPS</span>
            <strong>{formatNumber(clips.length)}</strong>
          </div>
        </div>

        <div className="lf-stat-card">
          <div className="lf-stat-icon"><Check size={18} /></div>
          <div>
            <span>SELECTED CLIPS</span>
            <strong>{formatNumber(selectedIds.length)}</strong>
          </div>
        </div>

        <div className="lf-stat-card">
          <div className="lf-stat-icon"><Clock3 size={18} /></div>
          <div>
            <span>ESTIMATED DURATION</span>
            <strong>{formatDuration(totalDuration)}</strong>
          </div>
        </div>

        <div className="lf-stat-card">
          <div className="lf-stat-icon"><MonitorPlay size={18} /></div>
          <div>
            <span>OUTPUT FORMAT</span>
            <strong>1080p HD</strong>
          </div>
        </div>
      </div>

      <div className="lf-workspace">
        <div className="lf-library-panel">
          <div className="lf-panel-heading">
            <div>
              <span className="lf-section-kicker">SOURCE MATERIAL</span>
              <h2>Clip Library</h2>
              <p>
                {selectedStreamer?.name || "Select a streamer"} · {clips.length} clips
              </p>
            </div>
            <span className="lf-count">{visibleClips.length} RESULTS</span>
          </div>

          <div className="lf-search">
            <Search size={16} />
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search clips or creators..."
            />
          </div>

          <div className="lf-clip-list">
            {loadingClips ? (
              <div className="lf-empty">
                <RefreshCw className="lf-spin" size={24} />
                <strong>Loading clips...</strong>
              </div>
            ) : visibleClips.length === 0 ? (
              <div className="lf-empty">
                <Film size={28} />
                <strong>No clips found</strong>
                <p>Try another streamer or date range.</p>
              </div>
            ) : (
              visibleClips.map((clip) => {
                const selected = selectedIds.includes(clip.id);

                return (
                  <article
                    className={`lf-clip-card ${selected ? "selected" : ""}`}
                    key={clip.id}
                  >
                    <div className="lf-thumbnail">
                      {clip.thumbnail_url ? (
                        <img src={clip.thumbnail_url} alt="" />
                      ) : (
                        <div className="lf-no-thumbnail">
                          <Film size={22} />
                        </div>
                      )}
                      <span>{formatDuration(clip.duration)}</span>
                    </div>

                    <div className="lf-clip-info">
                      <strong title={clip.title}>{clip.title}</strong>
                      <span>{clip.creator || clip.platform}</span>
                      <div className="lf-clip-meta">
                        <span><Eye size={12} /> {formatNumber(clip.views)}</span>
                        <span><Zap size={12} /> {Number(clip.viral_score || 0).toFixed(0)}</span>
                      </div>
                    </div>

                    <button
                      className={`lf-add-button ${selected ? "added" : ""}`}
                      onClick={() => toggleClip(clip.id)}
                      disabled={isBusy}
                      title={selected ? "Remove from timeline" : "Add to timeline"}
                    >
                      {selected ? <Check size={17} /> : <Plus size={17} />}
                    </button>
                  </article>
                );
              })
            )}
          </div>
        </div>

        <div className="lf-timeline-panel">
          <div className="lf-panel-heading">
            <div>
              <span className="lf-section-kicker">YOUR EDIT</span>
              <h2>Video Timeline</h2>
              <p>Arrange clips in the order you want.</p>
            </div>
            <span className="lf-count">{selectedIds.length} CLIPS</span>
          </div>

          <div className="lf-preview">
            <div className="lf-preview-screen">
              <div className="lf-preview-content">
                <MonitorPlay size={34} />
                <strong>LONG-FORM PREVIEW</strong>
                <span>1920 × 1080 · 16:9</span>
                <small>Preview will be available after rendering.</small>
              </div>
              <span className="lf-preview-format">16:9</span>
            </div>
          </div>

          <div className="lf-timeline-title">
            <div>
              <strong>Sequence</strong>
              <span>{formatDuration(totalDuration)} total</span>
            </div>
            <button
              onClick={() => setSelectedIds([])}
              disabled={selectedIds.length === 0 || isBusy}
              title="Clear timeline"
            >
              <Trash2 size={15} /> Clear
            </button>
          </div>

          <div className="lf-sequence">
            {selectedClips.length === 0 ? (
              <div className="lf-timeline-empty">
                <Plus size={24} />
                <strong>Your timeline is empty</strong>
                <p>Add clips from the library to start building your video.</p>
              </div>
            ) : (
              selectedClips.map((clip, index) => (
                <div className="lf-sequence-item" key={clip.id}>
                  <div className="lf-sequence-number">
                    {String(index + 1).padStart(2, "0")}
                  </div>

                  <div className="lf-sequence-thumb">
                    {clip.thumbnail_url ? (
                      <img src={clip.thumbnail_url} alt="" />
                    ) : (
                      <Film size={17} />
                    )}
                  </div>

                  <div className="lf-sequence-info">
                    <strong>{clip.title}</strong>
                    <span>{formatDuration(clip.duration)} · {clip.platform}</span>
                  </div>

                  <div className="lf-sequence-actions">
                    <button
                      onClick={() => moveClip(index, -1)}
                      disabled={index === 0 || isBusy}
                      title="Move up"
                    >
                      <ChevronUp size={16} />
                    </button>
                    <button
                      onClick={() => moveClip(index, 1)}
                      disabled={index === selectedClips.length - 1 || isBusy}
                      title="Move down"
                    >
                      <ChevronDown size={16} />
                    </button>
                    <button
                      onClick={() => removeClip(clip.id)}
                      disabled={isBusy}
                      title="Remove clip"
                    >
                      <X size={16} />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>

          <div className="lf-render-area">
            <div className="lf-render-info">
              <div>
                <span className="lf-section-kicker">FINAL OUTPUT</span>
                <strong>1080p · MP4 · H.264</strong>
              </div>
              <span className="lf-render-duration">
                {formatDuration(totalDuration)}
              </span>
            </div>

            {job && (
              <div className="lf-progress-area">
                <div className="lf-progress-label">
                  <span>{job.message || "Preparing..."}</span>
                  <strong>{job.progress || 0}%</strong>
                </div>
                <div className="lf-progress-track">
                  <div
                    className="lf-progress-fill"
                    style={{ width: `${job.progress || 0}%` }}
                  />
                </div>
                <span className="lf-job-status">
                  {job.status === "completed"
                    ? "RENDER COMPLETE"
                    : job.status === "failed"
                    ? "RENDER FAILED"
                    : job.status === "queued"
                    ? "QUEUED"
                    : "RENDERING"}
                </span>
              </div>
            )}

            {job?.status === "completed" ? (
              <a
                className="lf-render-button lf-download-button"
                href={`${API}/longform/download/${job.job_id}`}
                target="_blank"
                rel="noreferrer"
              >
                <Download size={18} />
                Download video
              </a>
            ) : (
              <button
                className="lf-render-button"
                onClick={startRender}
                disabled={selectedIds.length === 0 || isBusy}
              >
                {isBusy ? (
                  <>
                    <RefreshCw size={17} className="lf-spin" />
                    Rendering video...
                  </>
                ) : (
                  <>
                    <Play size={17} fill="currentColor" />
                    Render long-form video
                  </>
                )}
              </button>
            )}

            <p className="lf-render-note">
              Original clip audio will be preserved. Clips are combined in timeline order.
            </p>
          </div>
        </div>
      </div>
    </section>
  );
}
