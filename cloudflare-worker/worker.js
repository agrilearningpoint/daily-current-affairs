/**
 * daily-ca-scheduler — Cloudflare Worker Cron Scheduler for agrilearningpoint/daily-current-affairs
 *
 * Eliminates GitHub Actions UTC cron lag (which can delay scheduled runs by 2–6 hours)
 * by firing exact IST triggers via GitHub's workflow_dispatch REST API for:
 *   - Daily generation (`daily.yml`): 00:30, 02:00, 03:30, 05:00 IST
 *   - Daily delivery (`daily-deliver.yml`): 05:58 (-> 06:00:05 IST), 06:15, 06:45, 07:30 IST
 *   - Weekly edition (`weekly.yml`): Sunday 08:00 IST (primary), 09:30 IST (retry)
 *   - Monthly edition (`monthly.yml`): 1st of month 09:00 IST (primary), 11:00 IST (retry)
 *
 * Triggered via Cloudflare Service Binding (`DAILY_CA_SCHEDULER`) from `exam-runner`'s
 * existing `* * * * *` cron (0 extra Cloudflare Free-tier cron slots).
 */

const DEFAULT_OWNER = "agrilearningpoint";
const DEFAULT_REPO = "daily-current-affairs";
const DEFAULT_REF = "main";
const UA = "daily-ca-scheduler-worker/2.0 (+https://github.com/agrilearningpoint/daily-current-affairs)";

// IST = UTC + 5h30m
function nowIST() {
  const now = new Date();
  return new Date(now.getTime() + 5.5 * 60 * 60 * 1000);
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

function nowISTDayOfWeek() {
  // 0 = Sunday, 1 = Monday, ..., 6 = Saturday
  return nowIST().getUTCDay();
}

function nowISTDayOfMonth() {
  // 1..31
  return nowIST().getUTCDate();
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

function summarizeJob(jobId, job) {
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

async function fetchJobsMap(env) {
  const owner = env.GITHUB_OWNER || DEFAULT_OWNER;
  const repo = env.GITHUB_REPO || DEFAULT_REPO;
  const ref = env.GITHUB_REF || DEFAULT_REF;

  const rawUrl = `https://raw.githubusercontent.com/${owner}/${repo}/${ref}/state/jobs.json?t=${Date.now()}`;
  const res = await fetch(rawUrl, {
    headers: { "User-Agent": UA, "Cache-Control": "no-cache" },
  });
  if (!res.ok) {
    return { ok: false, error: `HTTP ${res.status}`, jobs: {} };
  }
  const data = await res.json();
  return { ok: true, jobs: data.jobs || data };
}

async function fetchJobState(env, prefix, editionDate) {
  const jobId = `${prefix}_${editionDate}`;
  const map = await fetchJobsMap(env);
  if (!map.ok) {
    return { jobId, found: false, fetchError: map.error };
  }
  return summarizeJob(jobId, map.jobs[jobId] || null);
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

async function runPeriodicTick(env, kind, workflowFile, editionDate, cronExpr) {
  const state = await fetchJobState(env, kind, editionDate);
  if (state.delivered) {
    return { action: "skip", kind, reason: `${state.jobId} already DELIVERED`, editionDate, cronExpr };
  }
  if (state.manualBlocked) {
    return { action: "skip", kind, reason: `${state.jobId} requires MANUAL_REVIEW_REQUIRED`, editionDate, cronExpr };
  }
  if (await hasActiveWorkflowRun(env, workflowFile)) {
    return { action: "skip", kind, reason: `${workflowFile} already queued or in_progress`, editionDate, cronExpr };
  }
  const res = await dispatchWorkflow(env, workflowFile, {
    date: editionDate,
    publish: "true",
    allow_revision: "false",
    reset: "false",
  });
  if (!res.ok) {
    await notifyAdminIfConfigured(env, `⚠️ Cloudflare Scheduler failed to dispatch ${workflowFile} (${editionDate}): ${res.error}`);
  }
  return { action: `dispatched_${kind}`, editionDate, cronExpr, result: res };
}

/**
 * Exact IST Dispatcher for Daily, Weekly & Monthly editions.
 *
 *   Daily generation : 00:30, 02:00, 03:30, 05:00 IST  -> daily.yml (scheduled_trigger=true)
 *   Daily delivery   : 05:58, 06:15, 06:45, 07:30 IST  -> daily-deliver.yml (publish=true)
 *   Weekly edition   : Sunday 08:00 & 09:30 IST        -> weekly.yml (publish=true)
 *   Monthly edition  : 1st of month 09:00 & 11:00 IST  -> monthly.yml (publish=true)
 */
async function runScheduledTick(env, cronExpr, forcedScope = null) {
  const editionDate = todayISTDate();
  const hhmm = nowISTHHMM();
  const dow = nowISTDayOfWeek();
  const dom = nowISTDayOfMonth();

  // Explicit Weekly / Monthly scope routing
  if (forcedScope === "weekly" || (!forcedScope && dow === 0 && (hhmm === 8 * 60 || hhmm === 9 * 60 + 30))) {
    return runPeriodicTick(env, "weekly", "weekly.yml", editionDate, cronExpr);
  }
  if (forcedScope === "monthly" || (!forcedScope && dom === 1 && (hhmm === 9 * 60 || hhmm === 11 * 60))) {
    return runPeriodicTick(env, "monthly", "monthly.yml", editionDate, cronExpr);
  }

  // Daily generation & delivery routing
  const state = await fetchJobState(env, "daily", editionDate);

  if (state.delivered) {
    return { action: "skip", kind: "daily", reason: `${state.jobId} already DELIVERED`, editionDate, cronExpr };
  }
  if (state.manualBlocked) {
    return { action: "skip", kind: "daily", reason: `${state.jobId} requires MANUAL_REVIEW_REQUIRED`, editionDate, cronExpr };
  }
  if (state.missedWindow) {
    return { action: "skip", kind: "daily", reason: `${state.jobId} already MISSED_DELIVERY_WINDOW`, editionDate, cronExpr };
  }

  const isDeliverySlot = hhmm >= 5 * 60 + 55;

  if (!isDeliverySlot) {
    if (state.readyForDelivery) {
      return { action: "skip", kind: "daily", reason: `${state.jobId} already READY_FOR_DELIVERY (awaiting 06:00 IST)`, editionDate, cronExpr };
    }
    if (await hasActiveWorkflowRun(env, "daily.yml")) {
      return { action: "skip", kind: "daily", reason: "daily.yml already queued or in_progress", editionDate, cronExpr };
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

  if (state.readyForDelivery) {
    if (await hasActiveWorkflowRun(env, "daily-deliver.yml")) {
      return { action: "skip", kind: "daily", reason: "daily-deliver.yml already queued or in_progress", editionDate, cronExpr };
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

  if (hhmm < 13 * 60 + 25) {
    if (await hasActiveWorkflowRun(env, "daily.yml")) {
      return { action: "skip", kind: "daily", reason: "daily.yml recovery already queued or in_progress", editionDate, cronExpr };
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

  return { action: "skip", kind: "daily", reason: "past 13:25 IST late-generation cutoff", editionDate, cronExpr };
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
    const scope = url.searchParams.get("scope") || null;

    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      const map = await fetchJobsMap(env);
      const jobs = map.jobs || {};
      return new Response(
        JSON.stringify(
          {
            worker: "daily-ca-scheduler",
            version: "2.0",
            repo: `${env.GITHUB_OWNER || DEFAULT_OWNER}/${env.GITHUB_REPO || DEFAULT_REPO}`,
            edition_date_ist: editionDate,
            now_ist: nowIST().toISOString().replace("Z", "+05:30"),
            github_token_configured: Boolean(env.GITHUB_TOKEN),
            edition_state: summarizeJob(`daily_${editionDate}`, jobs[`daily_${editionDate}`] || null),
            weekly_state: summarizeJob(`weekly_${editionDate}`, jobs[`weekly_${editionDate}`] || null),
            monthly_state: summarizeJob(`monthly_${editionDate}`, jobs[`monthly_${editionDate}`] || null),
            crons_ist: [
              "00:30 IST (daily.yml generation)",
              "02:00 IST (daily.yml recovery #1)",
              "03:30 IST (daily.yml recovery #2)",
              "05:00 IST (daily.yml pre-delivery check)",
              "05:58 IST (daily-deliver.yml -> delivers 06:00:05 IST)",
              "06:15 IST (delivery retry #1)",
              "06:45 IST (delivery retry #2)",
              "07:30 IST (morning safety net)",
              "Sunday 08:00 IST (weekly.yml primary)",
              "Sunday 09:30 IST (weekly.yml retry)",
              "1st of month 09:00 IST (monthly.yml primary)",
              "1st of month 11:00 IST (monthly.yml retry)",
            ],
          },
          null,
          2
        ),
        { headers: { "Content-Type": "application/json" } }
      );
    }

    if (request.method === "POST") {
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
      } else if (url.pathname === "/trigger/weekly") {
        result = await runPeriodicTick(env, "weekly", "weekly.yml", editionDate, "http-weekly");
      } else if (url.pathname === "/trigger/monthly") {
        result = await runPeriodicTick(env, "monthly", "monthly.yml", editionDate, "http-monthly");
      } else if (url.pathname === "/trigger/tick") {
        result = await runScheduledTick(env, "service-relay-tick", scope);
      } else {
        return new Response("Not Found", { status: 404 });
      }
      return new Response(JSON.stringify(result, null, 2), {
        status: result.ok === false ? 502 : 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    return new Response("Not Found", { status: 404 });
  },
};
