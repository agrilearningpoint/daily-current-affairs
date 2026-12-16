# -*- coding: utf-8 -*-
"""
MCQ GENERATOR AGENT v5 — one validated MCQ per final story, FAIL-CLOSED.

Every story printed in the PDF is a question unit, so a story without a valid
MCQ would silently disappear from the edition (run 41425513692: 15 stories,
8 MCQs, 7 stories missing).  This stage therefore:

1. asks the LLM for the reference-format MCQ of each story, checking every
   attempt against the schema *and* the generic validator (retry with the
   rejection reasons);
2. falls back per story to bilingual deterministic templates, then to the
   legacy templates — the first candidate that passes ``validate_mcqs`` wins;
3. drops a story only when no candidate validates, and promotes the next
   reserve story (built by stage 12) in its place, so the edition keeps its
   target count;
4. writes the validated MCQs and the reconciled content (items == stories
   with an MCQ) atomically.  Validation failure still stops the pipeline.
"""
import logging
import os

COMMAND = "Generate one validated bilingual MCQ per final story; backfill from reserves. Validation failure = pipeline failure."
MASTER_RULE = "Student Value First. Accuracy Before Speed. Quality Before Quantity. Never invent facts."


class Agent:
    def __init__(self, job_id, job_type, context):
        self.job_id = job_id
        self.job_type = job_type
        self.context = context
        self.name = "MCQ GENERATOR AGENT v5 (FAIL-CLOSED)"

    def run(self):
        from pipeline.state import CONTENT_DIR, MCQ_DIR, data_path, read_json, write_json_atomic
        from pipeline.content import (_build_pools, _evidence_text, _qkey, refresh_content_summaries,
                                      renumber_mcqs, validate_mcqs)
        from pipeline.mcq_builder import candidates_for_item, first_valid
        from pipeline.mcq_schema import generate_llm_mcqs, llm_mode_enabled

        content_path = data_path(CONTENT_DIR, self.job_id)
        content = read_json(content_path)
        stage12_pool = content.get("_stage12_pool")
        if isinstance(stage12_pool, dict) and stage12_pool.get("items"):
            items = [i for i in (stage12_pool.get("items") or []) if isinstance(i, dict)]
            reserves = [i for i in (stage12_pool.get("reserve_items") or []) if isinstance(i, dict)]
        else:
            items = [i for i in (content.get("items") or []) if isinstance(i, dict)]
            reserves = [i for i in (content.get("reserve_items") or []) if isinstance(i, dict)]
            content["_stage12_pool"] = {"items": list(items), "reserve_items": list(reserves)}
        target = len(items)
        logging.info(f"[{self.name}] Generating MCQs for {target} items ({len(reserves)} reserve(s))...")

        from pipeline.mcq_examiner import examine_mcq

        def _check(m, item):
            ok, rej = validate_mcqs([m], [item])
            if not ok:
                return list(rej[0].get("errors") or ["rejected"])
            verdict = examine_mcq(m, item, blind_verify=False)
            return list(verdict.get("critical_errors") or []) if not verdict.get("passed", True) else []

        use_llm = llm_mode_enabled()

        def _llm_for(batch):
            if not use_llm or not batch:
                return {}
            try:
                return generate_llm_mcqs(batch, _evidence_text, extra_check=_check)
            except Exception as exc:
                logging.warning(f"[{self.name}] LLM MCQ schema pass failed, using templates: {exc}")
                return {}

        llm_mcqs = _llm_for(items)
        self.context["mcqs_llm_schema"] = len(llm_mcqs)

        pools = _build_pools(items + reserves)
        reserves_all = list(reserves)
        llm_one_cache = {}
        recovery_done = [False]

        def _llm_for_one(ci):
            """Memoised single-story LLM pass — avoids hammering when all providers are
            in cooldown on pass 1, while always re-asking after recovery sleep."""
            eid = str(ci.get("event_id", ""))
            got = llm_one_cache.get(eid)
            if got is None:
                if not recovery_done[0]:
                    try:
                        from pipeline import ai_router
                        if ai_router.all_providers_recovery_wait() is not None:
                            return {}
                    except Exception:
                        pass
                got = _llm_for([ci])
                if got.get(eid):
                    llm_one_cache[eid] = got
            return got or {}

        def _classify_drop(reason_list):
            joined = " ".join(str(r or "").lower() for r in (reason_list or []))
            try:
                from pipeline import ai_router
                fk = ai_router.last_failure_kind()
            except Exception:
                fk = None
            if fk == "rate_limit":
                return "provider_rate_limit"
            if fk == "timeout":
                return "provider_timeout"
            if "duplicate" in joined:
                return "duplicate"
            if "schema:" in joined:
                return "schema_invalid"
            return "grounding_failed"

        def _build(seed_seen, variant_ctx=None):
            """Assign one validated MCQ per story.

            ``seed_seen`` holds fingerprints of questions a *previous* edition
            printed, so they are skipped here exactly like an in-run duplicate;
            pass an empty set for the pre-history behaviour.
            """
            final_items, mcqs, seen_q, dropped = [], [], set(seed_seen or ()), []
            spare_cands = {}
            work_reserves = list(reserves_all)

            def _assign(ci, llm_map):
                eid = str(ci.get("event_id", ""))
                llm = (llm_map or {}).get(eid)
                if llm is None and use_llm:
                    # Single-story dedicated request (skipped cleanly if all providers are cooled down).
                    llm = (_llm_for_one(ci) or {}).get(eid)
                cands = candidates_for_item(ci, _evidence_text(ci), pools, items + reserves_all,
                                            llm, variant_ctx)
                spare_cands[str(ci.get("event_id", ""))] = cands
                m, reasons = first_valid(cands, ci, seen_q)
                if m is None:
                    # Always say why the generators declined and classify provider vs content reason.
                    reasons = reasons or ["no MCQ candidate could be grounded in the story (every generator declined)"]
                    cat = _classify_drop(reasons)
                    dropped.append({
                        "event_id": ci.get("event_id"),
                        "headline": ci.get("headline_en", "")[:90],
                        "category": cat,
                        "reasons": reasons[:6],
                    })
                    logging.warning(f"[{self.name}] no valid MCQ for {ci.get('event_id')} ({cat}): {reasons[:4]}")
                    return False
                seen_q.add(_qkey(m.get("question_en")))
                final_items.append(ci)
                mcqs.append(m)
                return True

            for ci in items:
                _assign(ci, llm_mcqs)

            promoted = 0
            while len(final_items) < target and work_reserves:
                ci = work_reserves.pop(0)
                if _assign(ci, _llm_for_one(ci)):
                    promoted += 1
            if promoted:
                logging.info(f"[{self.name}] promoted {promoted} reserve stor(y/ies) to keep {len(final_items)}/{target}")

            # Rich/all-exam editions: PDF QA requires at least min(10, 2 x stories) MCQs,
            # and daily targets ~25-40 genuinely distinct verified questions when story
            # evidence supports a second template/concept question without filler.
            try:
                mcq_goal = int(os.getenv("ALP_TARGET_MCQS_DAILY", "25") or 25)
            except ValueError:
                mcq_goal = 25
            want = min(2 * len(final_items), max(min(10, 2 * len(final_items)), mcq_goal))
            if len(mcqs) < want:
                extra = []
                for ci in final_items:
                    if len(mcqs) + len(extra) >= want:
                        break
                    used = {_qkey(m.get("question_en")) for m in mcqs if m.get("event_id") == ci.get("event_id")}
                    rest = [c for c in spare_cands.get(str(ci.get("event_id", "")), [])
                            if _qkey(c.get("question_en")) not in used]
                    m2, _ = first_valid(rest, ci, seen_q)
                    if m2 is not None:
                        seen_q.add(_qkey(m2.get("question_en")))
                        extra.append(m2)
                if extra:
                    order = {str(i.get("event_id")): n for n, i in enumerate(final_items)}
                    mcqs = sorted(mcqs + extra, key=lambda m: order.get(str(m.get("event_id")), 10 ** 6))
                    logging.info(f"[{self.name}] sparse edition: added {len(extra)} second question(s)")

            return {"final_items": final_items, "mcqs": mcqs, "seen_q": seen_q, "dropped": dropped,
                    "promoted": promoted, "reserves_left": work_reserves, "spare_cands": spare_cands}

        # ── Cross-edition memory: prefer a question no recent edition printed ──
        # Measured over 18 published editions: the MSP concept question reprinted
        # in 3 of the last 4. History only ever *prefers* — when skipping recent
        # questions would leave the edition below its target the whole assignment
        # is rebuilt without the filter, so a sparse news day cannot fail a run.
        from pipeline import mcq_history
        from pipeline.mcq_quality import job_date_of
        job_date = job_date_of(self.job_id, content)
        hist = mcq_history.load()
        recent = mcq_history.recent_qkeys(hist, job_date)
        # Rotation context: which concept phrasings earlier editions already used.
        variant_ctx = {"edition_date": job_date, "history": hist}
        built = _build(recent, variant_ctx)
        if mcq_history.should_relax(recent, len(built["final_items"]), target, len(built["mcqs"])):
            logging.warning(
                f"[{self.name}] MCQ history skipped {len(recent)} recent question(s) and left "
                f"{len(built['final_items'])}/{target} stories with {len(built['mcqs'])} MCQ(s) — "
                f"rebuilding without the history filter")
            built = _build(set(), variant_ctx)
            self.context["mcq_history_relaxed"] = True

        # ── Provider-recovery retry (2026-11-13) ────────────────────────────
        # A free-tier 429/timeout storm can park every provider mid-stage; the
        # stories then die with "every generator declined" and the edition
        # sinks at the QA floor even though the cooldowns expire in ~2 minutes.
        # Wait once for the soonest provider and rebuild; empty single-pass
        # results are not cached, so the retry really re-asks.
        floor = max(0, target - 2)
        if len(built["final_items"]) < floor:
            try:
                from pipeline import ai_router
                import time as _time
                wait_s = ai_router.all_providers_recovery_wait()
                left = ai_router.ai_time_left()
                cap = float(os.getenv("ALP_MCQ_RECOVERY_WAIT", "300") or 300)
                if wait_s is not None and 2.0 <= wait_s <= cap \
                        and (left is None or wait_s + 60.0 <= left):
                    logging.warning(
                        f"[{self.name}] all AI providers cooled down; waiting {wait_s:.0f}s "
                        f"for recovery, then retrying {floor - len(built['final_items']) + 1}+ missing stor(y/ies)")
                    _time.sleep(wait_s)
                    recovery_done[0] = True
                    retry_ctx = dict(variant_ctx or {})
                    retry_ctx.setdefault("edition_date", job_date)
                    retry_ctx.setdefault("history", hist)
                    rebuilt = _build(set(), retry_ctx)
                    if len(rebuilt["final_items"]) > len(built["final_items"]):
                        logging.info(
                            f"[{self.name}] recovery retry lifted the edition "
                            f"{len(built['final_items'])} -> {len(rebuilt['final_items'])} stories")
                        built = rebuilt
                        self.context["mcq_provider_recovery"] = True
                elif wait_s is not None:
                    budget_txt = "n/a" if left is None else f"{left:.0f}s"
                    logging.warning(
                        f"[{self.name}] providers cooled down for {wait_s:.0f}s (stage budget "
                        f"left: {budget_txt}) — not waiting")
            except Exception as exc:  # recovery is a salvage aid, never fatal
                logging.warning(f"[{self.name}] provider-recovery retry failed: {exc}")

        final_items = built["final_items"]
        mcqs = built["mcqs"]
        seen_q = built["seen_q"]
        dropped = built["dropped"]
        promoted = built["promoted"]
        reserves = built["reserves_left"]

        # Dimension A: Content category balancing (Current Affairs / Static GK / Agriculture / Quick Bites)
        # Only applied when editorially enabled (`ALP_MCQ_CATEGORY_DISTRIBUTION=1`) and kept strictly
        # independent from Dimension B (question format).
        category_distribution_report = {}
        format_distribution_report = {}
        from pipeline.mcq_distribution import (
            classify_question_format,
            enforce_format_distribution,
            enforce_mcq_distribution,
        )

        def _dist_valid(cand, ci, sq):
            if _qkey(cand.get("question_en")) in sq:
                return False
            ok_v, _ = validate_mcqs([cand], [ci])
            if not ok_v:
                return False
            verdict = examine_mcq(cand, ci, blind_verify=False)
            return bool(verdict.get("passed", True))

        if os.getenv("ALP_MCQ_CATEGORY_DISTRIBUTION", os.getenv("ALP_MCQ_DISTRIBUTION_85_5_5_5", "1")) == "1":
            try:
                try:
                    goal_n = int(os.getenv("ALP_TARGET_MCQS_DAILY", str(len(mcqs))) or len(mcqs))
                except ValueError:
                    goal_n = len(mcqs)
                target_n = min(max(len(mcqs), min(2 * max(len(final_items), 1), goal_n)), max(len(mcqs), goal_n))

                mcqs, final_items, reserves, category_distribution_report = enforce_mcq_distribution(
                    mcqs,
                    final_items,
                    reserves,
                    target_total=target_n,
                    evidence_fn=_evidence_text,
                    candidates_fn=lambda ci, ev: candidates_for_item(ci, ev, pools, items + reserves_all, None, variant_ctx),
                    validator_fn=_dist_valid,
                    qkey_fn=_qkey,
                )
                logging.info(f"[{self.name}] Content category distribution: {category_distribution_report.get('actual_counts')} vs target {category_distribution_report.get('target_counts')}")
            except Exception as exc:
                logging.warning(f"[{self.name}] Content category distribution skipped: {exc}")

        # Dimension B: Question-format 85/5/5/5 distribution
        #   (straight / statement_based / correctly_matched / not_incorrect)
        # Always independent of content category; invalid questions are never fabricated.
        if os.getenv("ALP_MCQ_FORMAT_DISTRIBUTION_85_5_5_5", "1") == "1":
            try:
                mcqs, format_distribution_report = enforce_format_distribution(
                    mcqs,
                    final_items,
                    evidence_fn=_evidence_text,
                    validator_fn=_dist_valid,
                    qkey_fn=_qkey,
                )
                logging.info(f"[{self.name}] Question format distribution (85/5/5/5): {format_distribution_report.get('actual_counts')} vs target {format_distribution_report.get('target_counts')}")
            except Exception as exc:
                logging.warning(f"[{self.name}] Question format distribution fallback: {exc}")

        for m in mcqs:
            if isinstance(m, dict) and not m.get("question_type"):
                m["question_type"] = classify_question_format(m)

        self.context["mcq_history_recent"] = len(recent)
        if recent:
            logging.info(f"[{self.name}] MCQ history: {len(recent)} question(s) from earlier editions skipped")

        by_type = {}
        for m in mcqs:
            by_type[m.get("type", "?")] = by_type.get(m.get("type", "?"), 0) + 1
        logging.info(f"[{self.name}] MCQ sources: {by_type}")

        # ═══════════════ FAIL-CLOSED whole-set validation (same as stage 17) ═══════════════
        try:
            valid_mcqs, rejected = validate_mcqs(mcqs, final_items)
        except Exception as e:
            error_msg = f"MCQ validation failed with exception: {e}. Cannot proceed with unvalidated MCQs."
            logging.error(f"[{self.name}] {error_msg}")
            self.context["stage_failed"] = error_msg
            raise RuntimeError(error_msg)
        if rejected:  # cannot normally happen: every MCQ was validated individually
            bad = {str(r.get("event_id")) for r in rejected}
            final_items = [i for i in final_items if str(i.get("event_id")) not in bad]
            logging.warning(f"[{self.name}] whole-set validation removed {len(rejected)} MCQ(s)")
        if not valid_mcqs:
            error_msg = f"MCQ validation returned 0 valid MCQs for {target} stories"
            logging.error(f"[{self.name}] {error_msg}")
            self.context["stage_failed"] = error_msg
            raise RuntimeError(error_msg)

        min_mcqs = min(8, target)
        if len(valid_mcqs) < min_mcqs:
            error_msg = (f"only {len(valid_mcqs)} valid MCQs for {target} news (need >={min_mcqs}). "
                         "Validation is working correctly - rejecting low quality.")
            logging.error(f"[{self.name}] {error_msg}")
            self.context["stage_failed"] = error_msg
            raise RuntimeError(error_msg)

        renumber_mcqs(valid_mcqs)
        # Sanitize MCQ prose fields against untrusted markup / dangling fragments
        from pipeline.content_sanitizer import strip_untrusted_markup, repair_dangling_sentence
        for m in valid_mcqs:
            if not isinstance(m, dict):
                continue
            for qk in ("question_en", "question_hi", "explanation_en", "explanation_hi"):
                val = str(m.get(qk) or "").strip()
                if val:
                    cleaned = strip_untrusted_markup(val)
                    if qk.startswith("explanation_"):
                        cleaned = repair_dangling_sentence(cleaned, drop_if_unrepairable=False) or cleaned
                    m[qk] = cleaned
            for ok in ("options", "options_hi"):
                if isinstance(m.get(ok), list):
                    m[ok] = [strip_untrusted_markup(str(o or "")) for o in m[ok]]
        # Spread the keyed answer over A-E (generators tend to put it first);
        # seeded by job date + question index so re-runs are identical.
        from pipeline.mcq_quality import balance_answer_positions, letter_spread
        balance_answer_positions(valid_mcqs, job_date_of(self.job_id, content))
        logging.info(f"[{self.name}] answer-key spread: {letter_spread(valid_mcqs)}")
        write_json_atomic(data_path(MCQ_DIR, self.job_id), valid_mcqs)

        # Remember what this edition printed so the next one can avoid repeating
        # it. Fail-open: history is a variety aid, never a correctness gate.
        try:
            added = mcq_history.record(hist, valid_mcqs, job_date)
            if mcq_history.save(hist):
                logging.info(f"[{self.name}] MCQ history: recorded {added} question(s) for {job_date} "
                             f"({mcq_history.stats(hist, job_date)})")
        except Exception as exc:
            logging.warning(f"[{self.name}] MCQ history not updated: {exc}")

        # Content now lists exactly the stories that have a question unit.
        content["items"] = final_items
        content["reserve_items"] = reserves
        provider_outage_drops = sum(
            1 for d in dropped if d.get("category") in {"provider_rate_limit", "provider_timeout"}
        )
        content["mcq_reconciliation"] = {
            "target": target,
            "final": len(final_items),
            "promoted_reserves": promoted,
            "reserves_remaining": len(reserves),
            "reserves_exhausted": len(final_items) < target and not reserves,
            "provider_outage_drops": provider_outage_drops,
            "content_grounding_drops": len(dropped) - provider_outage_drops,
            "dropped_no_mcq": dropped,
        }
        if category_distribution_report:
            content["mcq_category_distribution"] = category_distribution_report
        if format_distribution_report:
            content["mcq_format_distribution"] = format_distribution_report
            self.context["mcq_format_distribution"] = format_distribution_report
        if category_distribution_report or format_distribution_report:
            content["mcq_distribution"] = {
                "content_category": category_distribution_report,
                "question_format": format_distribution_report,
            }
            self.context["mcq_distribution"] = content["mcq_distribution"]
        refresh_content_summaries(content)
        write_json_atomic(content_path, content)

        if len(final_items) < target:
            logging.warning(f"[{self.name}] edition has {len(final_items)}/{target} stories "
                            f"(reserves exhausted; {len(dropped)} without a valid MCQ)")
        logging.info(f"[{self.name}] ✓ Final: {len(valid_mcqs)} VALIDATED MCQs for {len(final_items)} stories")
        self.context["mcqs_generated"] = len(valid_mcqs)
        self.context["stories_final"] = len(final_items)
        self.context["validation_method"] = "mcq_validator_v2"
        self.context["validation_status"] = "PASSED"
        return self.context

    def verify(self):
        return not self.context.get("stage_failed")


if __name__ == "__main__":
    from pipeline.artifacts import run_agent
    logging.basicConfig(level=logging.INFO)
    run_agent(Agent)
