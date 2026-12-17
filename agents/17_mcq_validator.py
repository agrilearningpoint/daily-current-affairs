# -*- coding: utf-8 -*-
"""
MCQ VALIDATOR AGENT v4 — FAIL-CLOSED Standalone Validation
CRITICAL FIX: This agent performs ADDITIONAL validation on MCQs from Agent 16.
If validation fails, pipeline STOPS. No unvalidated MCQs can pass.
"""
import logging

COMMAND = "Validate MCQs for quality, correctness, and exam-readiness. Failure = pipeline failure."
MASTER_RULE = "Student Value First. Accuracy Before Speed. Quality Before Quantity."


class Agent:
    def __init__(self, job_id, job_type, context):
        self.job_id = job_id
        self.job_type = job_type
        self.context = context
        self.name = "MCQ VALIDATOR AGENT v4 (FAIL-CLOSED)"

    def run(self):
        from pipeline.state import MCQ_DIR, CONTENT_DIR, data_path, read_json, write_json_atomic
        
        mcqs = read_json(data_path(MCQ_DIR, self.job_id), [])
        content = read_json(data_path(CONTENT_DIR, self.job_id))
        items = content.get("items", [])
        
        if not mcqs:
            error_msg = "No MCQs to validate - Agent 16 should have generated MCQs"
            logging.error(f"[{self.name}] {error_msg}")
            self.context["stage_failed"] = error_msg
            raise RuntimeError(error_msg)
        
        logging.info(f"[{self.name}] Validating {len(mcqs)} MCQs from Agent 16...")
        
        # ═══════════════════════════════════════════════════════════
        # CRITICAL: FAIL-CLOSED VALIDATION
        # If validation module fails or returns 0 valid MCQs, pipeline STOPS
        # ═══════════════════════════════════════════════════════════
        
        validation_method = "none"
        validated_mcqs = []
        
        try:
            from pipeline.content import validate_mcqs
            from pipeline.mcq_distribution import validate_question_formats
            from pipeline.mcq_examiner import examine_mcq_set
            
            logging.info(f"[{self.name}] Running mcq_validator (FAIL-CLOSED)...")
            validated_mcqs, rejected_mcqs = validate_mcqs(mcqs, items)
            strict_qt = bool(
                content.get("mcq_format_distribution") is not None
                or any(isinstance(m, dict) and m.get("question_type") is not None for m in mcqs)
            )
            validated_mcqs, fmt_rejected, fmt_report = validate_question_formats(validated_mcqs, strict=strict_qt)
            validated_mcqs, examiner_rejected, examiner_report = examine_mcq_set(validated_mcqs, items)
            rejected_mcqs = list(rejected_mcqs) + list(fmt_rejected) + list(examiner_rejected)
            self.context["examiner_report"] = examiner_report
            self.context["mcq_format_report"] = fmt_report
            validation_method = "mcq_validator_v2+format+examiner"
            
            rejected = len(mcqs) - len(validated_mcqs)
            logging.info(f"[{self.name}] Validation: {len(validated_mcqs)}/{len(mcqs)} passed ({rejected} rejected)")

            # Replace any story whose MCQ was rejected from remaining verified reserves
            # BEFORE checking minimum MCQ counts so a salvageable rejection doesn't crash Stage 17.
            with_mcq = {str(m.get("event_id")) for m in validated_mcqs if m.get("event_id")}
            kept = [i for i in items if str(i.get("event_id")) in with_mcq] if with_mcq else []
            if rejected_mcqs and len(kept) < len(items):
                from pipeline.content import (_build_pools, _evidence_text, _qkey,
                                              refresh_content_summaries, renumber_mcqs)
                from pipeline.mcq_builder import candidates_for_item, first_valid

                reserves = [i for i in (content.get("reserve_items") or []) if isinstance(i, dict)]
                used_eids = {str(i.get("event_id")) for i in kept if i.get("event_id")}
                seen_q = {_qkey(m.get("question_en")) for m in validated_mcqs if m.get("question_en")}
                pools = _build_pools(kept + reserves)
                promoted_n = 0
                remaining_reserves = []
                for idx_r, res in enumerate(reserves):
                    if len(kept) >= len(items):
                        remaining_reserves.extend(reserves[idx_r:])
                        break
                    reid = str(res.get("event_id") or "")
                    if reid and reid in used_eids:
                        continue
                    cands = candidates_for_item(res, _evidence_text(res), pools, kept + reserves)
                    m_res, _ = first_valid(cands, res, seen_q)
                    if m_res is not None:
                        seen_q.add(_qkey(m_res.get("question_en")))
                        if reid:
                            used_eids.add(reid)
                        kept.append(res)
                        validated_mcqs.append(m_res)
                        promoted_n += 1
                    else:
                        remaining_reserves.append(res)
                if promoted_n:
                    renumber_mcqs(validated_mcqs)
                    logging.info(f"[{self.name}] promoted {promoted_n} reserve stor(y/ies) after Stage 17 rejection")
                content["items"] = kept
                content["reserve_items"] = remaining_reserves
                refresh_content_summaries(content)
                write_json_atomic(data_path(CONTENT_DIR, self.job_id), content)

            # CRITICAL: If validation returns 0 MCQs, this is a FAILURE
            if len(validated_mcqs) == 0:
                error_msg = f"MCQ validation returned 0 valid MCQs out of {len(mcqs)} provided"
                logging.error(f"[{self.name}] {error_msg}")
                self.context["stage_failed"] = error_msg
                raise RuntimeError(error_msg)
            
        except ImportError as e:
            # CRITICAL: If mcq_validator module not found, this is a FAILURE
            error_msg = f"mcq_validator module not available: {e}. Cannot proceed without validation."
            logging.error(f"[{self.name}] {error_msg}")
            self.context["stage_failed"] = error_msg
            raise RuntimeError(error_msg)
            
        except Exception as e:
            # CRITICAL: If validation throws exception, this is a FAILURE
            error_msg = f"MCQ validation failed with exception: {e}. Cannot proceed with unvalidated MCQs."
            logging.error(f"[{self.name}] {error_msg}")
            self.context["stage_failed"] = error_msg
            raise RuntimeError(error_msg)
        
        # Quality gate: minimum MCQs required
        min_mcqs = min(8, len(items))
        
        if len(validated_mcqs) < min_mcqs:
            error_msg = f"only {len(validated_mcqs)} valid MCQs after validation (need >={min_mcqs}). Validation is working correctly - rejecting low quality."
            logging.error(f"[{self.name}] {error_msg}")
            self.context["stage_failed"] = error_msg
            raise RuntimeError(error_msg)
        
        # Save ONLY validated MCQs
        write_json_atomic(data_path(MCQ_DIR, self.job_id), validated_mcqs)

        # Keep content and MCQs aligned (if no reserve promotion happened above).
        with_mcq = {str(m.get("event_id")) for m in validated_mcqs if m.get("event_id")}
        current_items = content.get("items", items)
        if with_mcq:
            kept = [i for i in current_items if str(i.get("event_id")) in with_mcq]
            if len(kept) < len(current_items):
                from pipeline.content import refresh_content_summaries
                logging.warning(f"[{self.name}] removing {len(current_items) - len(kept)} stor(y/ies) left without a valid MCQ")
                content["items"] = kept
                refresh_content_summaries(content)

        # Record final verified question-format distribution report
        _, _, final_fmt_report = validate_question_formats(validated_mcqs, strict=False)
        content["mcq_format_validation"] = final_fmt_report
        self.context["mcq_format_report"] = final_fmt_report
        write_json_atomic(data_path(CONTENT_DIR, self.job_id), content)
        
        logging.info(f"[{self.name}] ✓ Final: {len(validated_mcqs)} VALIDATED MCQs using {validation_method}")
        self.context["mcqs_validated"] = len(validated_mcqs)
        self.context["validation_method"] = validation_method
        self.context["validation_status"] = "PASSED"
        
        return self.context

    def verify(self):
        return not self.context.get("stage_failed")


if __name__ == "__main__":
    import logging
    from pipeline.artifacts import run_agent
    logging.basicConfig(level=logging.INFO)
    run_agent(Agent)
