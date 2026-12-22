/**
 * daily-ca-scheduler — Cloudflare Worker Cron Scheduler for agrilearningpoint/daily-current-affairs
 *
 * Eliminates GitHub Actions UTC-midnight cron lag (which can delay scheduled runs by 2–6 hours)
 * by firing exact IST cron triggers via GitHub's workflow_dispatch REST API.
 *
 * Required Cloudflare Worker Secret:
 *   - GITHUB_TOKEN : Fine-grained GitHub PAT with Actions (Read & write) + Contents (Read) on
 *                    agrilearningpoint/daily-current-affairs
 *
 * Optional Cloudflare Worker Vars / Secrets:
 *   - GITHUB_OWNER        (default: "agrilearningpoint")
 *   - GITHUB_REPO         (default: "daily-current-affairs")
 *   - GITHUB_REF          (default: "main")
 *   - ADMIN_SECRET        (optional bearer token for manual POST /trigger/* endpoints)
 *   - TELEGRAM_BOT_TOKEN  (optional: sends failure alert to ADMIN_ID if dispatch fails)
 *   - ADMIN_ID            (optional: Telegram chat ID for alerts)
 */

const DEFAULT_OWNER = "agrilearningpoint";
const DEFAULT_REPO = "daily-current-affairs";
const DEFAULT_REF = "main";
const UA = "daily-ca-scheduler-worker/1.0 (+https://github.com/agrilearningpoint/daily-current-affairs)";

// IST = UTC + 5h30m
function nowIST() {
  const now = new Date();
  const istMs = now.getTime() + 5.5 * 60 * 60 * 1000;
  return new Date(istMs);
}

function todayISTDate() {
  const d = nowIST();
  const yyyy = d.getUTCFullYear();
  const mm = String(d.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(d.getUTCDate()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd}`;
}

function nowISTHHMM() {
  const d = nowIST();
  return d.getUTCHours() * 60 + d.getUTCMinutes();
}

function ghHeaders(env) {
  const h = {
    "Accept": "application/vnd.github+json",
    "User-Agent": UA,
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (env.GITHUB_TOKEN) {
    h["Authorization"] = `Bearer ${env.GITHUB_TOKEN}`;
  }
  return h;
}

async function fetchTodayJobState(env, editionDate) {
  const owner = env.GITHUB_OWNER || DEFAULT_OWNER;
  const repo = env.GITHUB_REPO || DEFAULT_REPO;
  const ref = env.GITHUB_REF || DEFAULT_REF;
  const jobId = `daily_${editionDate}`;

  // Use raw GitHub URL with cache-busting timestamp (works even without token for public repo)
  const rawUrl = `https://raw.githubusercontent.com/${owner}/${repo}/${ref}/state/jobs.json?t=${Date.now()}`;
  const res = await fetch(rawUrl, {
    headers: { "User-Agent": UA, "Cache-Control": "no-cache" },
  });
  if (!res.ok) {
    return { jobId, found: false, fetchError: `HTTP ${res.status}` };
  }
  const data = await res.json();
  const jobs = data.jobs || data;
  const job = jobs[jobId] || null;
  if (!job) {
    return { jobId, found: false, job: null };
  }
  const status = String(job.status || "").toLowerCase();
  const lifecycle = String(job.lifecycle_state || "").toUpperCase();
  const runId = String(job.checkpoint_run_id || job.github_run_id || "");

  const delivered = status === "success" || lifecycle === "DELIVERED";
  const readyForDelivery =
    status === "awaiting_publish" &&
    /^\d+$/.test(runId) &&
    (lifecycle === "READY_FOR_DELIVERY" || Boolean(job.publish_not_before));
  const manualBlocked = Boolean(job.recovery_blocked) || lifecycle === "MANUAL_REVIEW_REQUIRED";
  const missedWindow = Boolean(job.missed_delivery_window) || lifecycle === "MISSED_DELIVERY_WINDOW";

  return {
    jobId,
    found: true,
    status,
    lifecycle,
    runId,
    delivered,
    readyForDelivery,
    manualBlocked,
    missedWindow,
    lastError: job.last_error || null,
    updatedAt: job.updated_at || null,
  };
}

async function hasActiveWorkflowRun(env, workflowFile) {
  const owner = env.GITHUB_OWNER || DEFAULT_OWNER;
  const repo = env.GITHUB_REPO || DEFAULT_REPO;
  const url = `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${workflowFile}/runs?per_page=5`;
  const res = await fetch(url, { headers: ghHeaders(env) });
  if (!res.ok) return false;
  const data = await res.json();
  const runs = data.workflow_runs || [];
  return runs.some((r) => r.status === "in_progress" || r.status === "queued" || r.status === "waiting");
}

async function dispatchWorkflow(env, workflowFile, inputs) {
  if (!env.GITHUB_TOKEN) {
    return { ok: false, status: 0, error: "GITHUB_TOKEN secret is not configured on Worker" };
  }
  const owner = env.GITHUB_OWNER || DEFAULT_OWNER;
  const repo = env.GITHUB_REPO || DEFAULT_REPO;
  const ref = env.GITHUB_REF || DEFAULT_REF;
  const url = `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${workflowFile}/dispatches`;

  const res = await fetch(url, {
    method: "POST",
    headers: {
      ...ghHeaders(env),
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref, inputs }),
  });

  if (res.status === 204) {
    return { ok: true, status: 204, workflow: workflowFile, inputs };
  }
  const text = await res.text();
  return { ok: false, status: res.status, workflow: workflowFile, error: text.slice(0, 400) };
}

async function notifyAdminIfConfigured(env, text) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.ADMIN_ID) return;
  try {
    await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chat_id: env.ADMIN_ID,
        text,
        disable_web_page_preview: true,
      }),
    });
  } catch (_) {
    // Non-fatal alert failure
  }
}

/**
 * Decide which workflow (if any) to trigger based on current IST time and live state/jobs.json.
 *
 * Cron schedule (all exact UTC -> IST):
 *   "0 19 * * *"  -> 00:30 IST : Primary generation wave (daily.yml, scheduled_trigger=true)
 *   "30 20 * * *" -> 02:00 IST : Generation recovery wave #1
 *   "0 22 * * *"  -> 03:30 IST : Generation recovery wave #2
 *   "30 23 * * *" -> 05:00 IST : Pre-delivery final generation check
 *   "28 0 * * *"  -> 05:58 IST : Primary delivery wave (daily-deliver.yml, publish=true -> delivers 06:00:05 IST)
 *   "45 0 * * *"  -> 06:15 IST : Delivery retry #1 (or late generation recovery if PDF still missing)
 *   "15 1 * * *"  -> 06:45 IST : Delivery retry #2 / morning catch-up
 *   "0 2 * * *"   -> 07:30 IST : Safety-net generation/delivery check
 */
async function runScheduledTick(env, cronExpr) {
  const editionDate = todayISTDate();
  const hhmm = nowISTHHMM();
  const state = await fetchTodayJobState(env, editionDate);

  if (state.delivered) {
    return { action: "skip", reason: `${state.jobId} already DELIVERED`, editionDate, cronExpr };
  }
  if (state.manualBlocked) {
    return { action: "skip", reason: `${state.jobId} requires MANUAL_REVIEW_REQUIRED`, editionDate, cronExpr };
  }
  if (state.missedWindow) {
    return { action: "skip", reason: `${state.jobId} already MISSED_DELIVERY_WINDOW`, editionDate, cronExpr };
  }

  // Delivery window starts at 05:55 IST (runner sleeps cleanly until 06:00:05 IST)
  const isDeliverySlot = hhmm >= 5 * 60 + 55;

  if (!isDeliverySlot) {
    // Generation window (00:30 – 05:54 IST)
    if (state.readyForDelivery) {
      return { action: "skip", reason: `${state.jobId} already READY_FOR_DELIVERY (awaiting 06:00 IST)`, editionDate, cronExpr };
    }
    if (await hasActiveWorkflowRun(env, "daily.yml")) {
      return { action: "skip", reason: "daily.yml already queued or in_progress", editionDate, cronExpr };
    }
    const res = await dispatchWorkflow(env, "daily.yml", {
      date: editionDate,
      publish: "false",
      scheduled_trigger: "true",
    });
    if (!res.ok) {
      await notifyAdminIfConfigured(env, `⚠️ Cloudflare Scheduler failed to dispatch daily.yml (${editionDate}): ${res.error}`);
    }
    return { action: "dispatched_generation", editionDate, cronExpr, result: res };
  }

  // Delivery & morning catch-up window (05:55 – 13:59 IST)
  if (state.readyForDelivery) {
    if (await hasActiveWorkflowRun(env, "daily-deliver.yml")) {
      return { action: "skip", reason: "daily-deliver.yml already queued or in_progress", editionDate, cronExpr };
    }
    const res = await dispatchWorkflow(env, "daily-deliver.yml", {
      date: editionDate,
      publish: "true",
    });
    if (!res.ok) {
      await notifyAdminIfConfigured(env, `⚠️ Cloudflare Scheduler failed to dispatch daily-deliver.yml (${editionDate}): ${res.error}`);
    }
    return { action: "dispatched_delivery", editionDate, cronExpr, result: res };
  }

  // Still not READY_FOR_DELIVERY during morning catch-up -> trigger generation recovery
  if (hhmm < 13 * 60 + 25) {
    if (await hasActiveWorkflowRun(env, "daily.yml")) {
      return { action: "skip", reason: "daily.yml recovery already queued or in_progress", editionDate, cronExpr };
    }
    const res = await dispatchWorkflow(env, "daily.yml", {
      date: editionDate,
      publish: "false",
      scheduled_trigger: "true",
    });
    if (!res.ok) {
      await notifyAdminIfConfigured(env, `⚠️ Cloudflare Scheduler failed to dispatch late daily.yml (${editionDate}): ${res.error}`);
    }
    return { action: "dispatched_late_generation", editionDate, cronExpr, result: res };
  }

  return { action: "skip", reason: "past 13:25 IST late-generation cutoff", editionDate, cronExpr };
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(
      runScheduledTick(env, event.cron || "manual").then((out) => {
        console.log(JSON.stringify(out));
      })
    );
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    const editionDate = url.searchParams.get("date") || todayISTDate();

    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      const state = await fetchTodayJobState(env, editionDate);
      return new Response(
        JSON.stringify(
          {
            worker: "daily-ca-scheduler",
            repo: `${env.GITHUB_OWNER || DEFAULT_OWNER}/${env.GITHUB_REPO || DEFAULT_REPO}`,
            edition_date_ist: editionDate,
            now_ist: nowIST().toISOString().replace("Z", "+05:30"),
            github_token_configured: Boolean(env.GITHUB_TOKEN),
            edition_state: state,
            crons_ist: [
              "00:30 IST (daily.yml generation)",
              "02:00 IST (daily.yml recovery #1)",
              "03:30 IST (daily.yml recovery #2)",
              "05:00 IST (daily.yml pre-delivery check)",
              "05:58 IST (daily-deliver.yml -> delivers 06:00:05 IST)",
              "06:15 IST (delivery retry #1)",
              "06:45 IST (delivery retry #2)",
              "07:30 IST (morning safety net)",
            ],
          },
          null,
          2
        ),
        { headers: { "Content-Type": "application/json" } }
      );
    }

    if (request.method === "POST" && (url.pathname === "/trigger/generate" || url.pathname === "/trigger/deliver" || url.pathname === "/trigger/tick")) {
      if (env.ADMIN_SECRET) {
        const auth = request.headers.get("Authorization") || "";
        if (auth !== `Bearer ${env.ADMIN_SECRET}`) {
          return new Response(JSON.stringify({ ok: false, error: "Unauthorized" }), {
            status: 401,
            headers: { "Content-Type": "application/json" },
          });
        }
      }
      let result;
      if (url.pathname === "/trigger/generate") {
        const publish = url.searchParams.get("publish") === "true" ? "true" : "false";
        result = await dispatchWorkflow(env, "daily.yml", {
          date: editionDate,
          publish,
          scheduled_trigger: publish === "true" ? "false" : "true",
        });
      } else if (url.pathname === "/trigger/deliver") {
        result = await dispatchWorkflow(env, "daily-deliver.yml", {
          date: editionDate,
          publish: "true",
        });
      } else {
        result = await runScheduledTick(env, "http-manual-tick");
      }
      return new Response(JSON.stringify(result, null, 2), {
        status: result.ok === false ? 502 : 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    return new Response("Not Found", { status: 404 });
  },
};
