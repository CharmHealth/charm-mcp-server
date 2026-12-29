from fastmcp import FastMCP, Context
from common.auth import resolve_auth
from common.app_views import app_result
from typing import Optional, List, Dict, Any, Literal, TypedDict, Union, Tuple
from datetime import date
from pydantic import BaseModel, Field


class VitalEntry(BaseModel):
    """A single vital sign reading with name, value, and unit."""
    vital_name: str = Field(description="Exact CharmHealth vital name (e.g., 'Height', 'Weight', 'Systolic BP')")
    vital_value: str = Field(description="The vital value, numeric only — no units (put units in vital_unit, not here)")
    vital_unit: str = Field(default="", description="Unit of measurement (e.g., 'ft', 'ins', 'lbs', 'mmHg')")
from api import CharmHealthAPIClient
from common.utils import (
    build_empty_page_guidance,
    build_params_from_locals,
    build_truncation_warning,
    failed_read_result,
    get_error_response,
    page_has_more,
    read_failure,
    set_list_truncated,
    strip_empty_values,
)
from common.filtering import filter_items
from common.field_validation import check_icd10, decode_boolean_status
from common.update_merge import log_merge, merge_update
import logging
import re
from telemetry import telemetry, with_tool_metrics

logger = logging.getLogger(__name__)

clinical_data_mcp = FastMCP(name="CharmHealth Clinical Data MCP Server")

@clinical_data_mcp.tool(app=True)
@with_tool_metrics()
async def managePatientVitals(
    action: Literal["add", "list", "update"],
    patient_id: str,
    encounter_id: Optional[str] = None,
    record_id: Optional[str] = None,
    
    # Vital signs data - can provide as dict, list of entries, or individual fields
    vitals: Optional[Union[Dict[str, str], List[VitalEntry]]] = None,
    
    # Individual vital fields
    vital_name: Optional[str] = None,
    vital_value: Optional[str] = None,
    vital_unit: Optional[str] = None,

    # List filters
    vital_name_filter: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: Optional[int] = None,

    # Date for add without encounter
    entry_date: Optional[date] = None,

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient vitals and vital signs.

    <usecase>
    Complete patient vital signs management - record vitals during encounters, review vital trends,
    update incorrect readings, and track patient health metrics over time. Essential for clinical monitoring.
    </usecase>
    
    <instructions>
    Actions:
    - "add": Record new vitals (requires patient_id + vitals dict OR individual vital fields, plus encounter_id OR entry_date; defaults to today if neither provided). Check available vitals with getPracticeInfo(info_type='vitals') first to ensure all vital names and units are correct.
    - "list": Show patient vital history (optionally filter by vital name and/or date range)
    - "update": Modify existing vital record (requires record_id + fields to change)
    
    Vitals Format:
    - As dict: keys are EXACT CharmHealth vital names, values are "value unit" strings.
      Example: {"Systolic BP": "120 mmHg", "Diastolic BP": "80 mmHg", "Weight": "150 lbs", "Temp": "98 F"}
    - Individual: vital_name="Systolic BP", vital_value="120", vital_unit="mmHg"

    IMPORTANT: vital_name must be the exact CharmHealth API name. NEVER include units inside the name.
    Correct: "Systolic BP" | Wrong: "Systolic BP (mmHg)" or "Blood Pressure"
    Known names: Weight, Height, BMI, Temp, Systolic BP, Diastolic BP, Pulse Rate, Pulse Pattern, Pulse Volume, Vision
    Call getPracticeInfo(info_type='vitals') to get the full list of valid names and units for this practice.

    List filters:
    - vital_name_filter: e.g., vital_name_filter="Blood Pressure" (matches case-insensitively, substring ok)
    - from_date / to_date: e.g., from_date="2025-01-01", to_date="2025-12-31"
    - limit: e.g., limit=20

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        vital_value: Numeric value only, no units and no descriptive text (e.g. "120", not "120 mmHg" or "blood pressure high"). Put the unit in vital_unit instead.
        encounter_id: Identifies the encounter the vitals are recorded against — from manageEncounter()'s own output. Not interchangeable with record_id.
        record_id: Identifies one specific vital record, for "update" only — must come from this tool's own "list" output. Never reuse an encounter_id or another tool's record_id here.
    """
    auth = resolve_auth("managePatientVitals")
    
    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "list":
                    # CH-2315: deliberately not paginated. ChartsAPIHandler.fetchPatientVitals
                    # (~ChartsAPIHandler.java:948) delegates to ConsultationUtil.
                    # getHealthVitalsForPatient with no Range/setRange call anywhere in that
                    # path — confirmed by reading the EHR backend source directly, not
                    # inferred from a sandbox response (a page that merely isn't full looks
                    # identical to a genuinely unpaginated endpoint). The EHR returns every
                    # vital entry for the patient; no list_truncated here is correct, not a
                    # gap. Don't "fix" this into paginating without re-confirming against the
                    # backend first.
                    response = await client.get(f"/patients/{patient_id}/vitals", params={})

                    # The endpoint answers under "vital_entries" (a live read on
                    # ehr2 from cortex, 2026-10-31). Reading only "vitals" reported
                    # total_count 0 while the entries sat next to it, and the
                    # view, which reads vital_entries first, drew them unfiltered.
                    entries = response.get("vital_entries") or response.get("vitals") or []
                    total_count = len(entries)

                    # Optionally filter inner vitals by name (and drop entries with no remaining vitals).
                    def _filter_entry_vitals(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                        if not vital_name_filter:
                            return entry

                        needle = str(vital_name_filter).casefold()
                        out = dict(entry)

                        if isinstance(out.get("vitals"), list):
                            vitals_list = []
                            for v in out.get("vitals", []):
                                name = str((v or {}).get("vital_name", "")).casefold()
                                if needle in name:
                                    vitals_list.append(v)
                            out["vitals"] = vitals_list
                            return out if vitals_list else None

                        if isinstance(out.get("vital_entries"), list):
                            new_entries = []
                            for ve in out.get("vital_entries", []):
                                ve_out = dict(ve or {})
                                if isinstance(ve_out.get("vitals"), list):
                                    ve_out["vitals"] = [
                                        v for v in ve_out.get("vitals", [])
                                        if needle in str((v or {}).get("vital_name", "")).casefold()
                                    ]
                                if ve_out.get("vitals"):
                                    new_entries.append(ve_out)
                            out["vital_entries"] = new_entries
                            return out if new_entries else None

                        # Unknown schema; keep entry unchanged.
                        return out

                    processed = []
                    for e in entries:
                        kept = _filter_entry_vitals(e)
                        if kept is not None:
                            processed.append(kept)

                    # Date filtering at entry level (best-effort across common keys)
                    wrappers: List[Dict[str, Any]] = []
                    for e in processed:
                        entry_date = (
                            e.get("entry_date")
                            or e.get("date")
                            or e.get("created_date")
                            or e.get("recorded_date")
                            or e.get("vital_date")
                        )
                        wrappers.append({**e, "_orig": e, "entry_date": entry_date})

                    first_pass = wrappers
                    if from_date:
                        first_pass = filter_items(first_pass, {"entry_date": {"op": "gte", "value": from_date}})["items"]
                    second_pass = first_pass
                    if to_date:
                        second_pass = filter_items(second_pass, {"entry_date": {"op": "lte", "value": to_date}})["items"]

                    # Apply limit after all filters
                    limited = filter_items(second_pass, filters=None, limit=limit)["items"] if limit is not None else second_pass

                    filtered_count = len(second_pass)
                    response["vitals"] = [w.get("_orig", w) for w in limited]
                    # Same filtered list under the endpoint's own key, so a
                    # reader of either key (and the view) sees what the
                    # filters kept, not the raw response.
                    response["vital_entries"] = response["vitals"]
                    response["total_count"] = total_count
                    response["filtered_count"] = filtered_count

                    if response.get("vitals"):
                        response["guidance"] = (
                            f"Found {total_count} vital sign records; {filtered_count} match the provided filters."
                            " Use this data to track patient health trends and clinical progress."
                        )
                    else:
                        response["guidance"] = "No vital signs found matching the provided filters. Use action='add' to record vitals during encounters."

                    return app_result(strip_empty_values(response), "vitals_list")
                    
                case "add":
                    vitals_list = []

                    if vitals:
                        if isinstance(vitals, list):
                            # List of VitalEntry — supports duplicate vital names (e.g., Height ft + ins)
                            vitals_list = [
                                {"vital_name": v.vital_name, "vital_value": v.vital_value, "vital_unit": v.vital_unit}
                                for v in vitals
                            ]
                        else:
                            # Dict format — parse "value unit" strings (legacy, no duplicate keys)
                            for vital_name_key, vital_value_with_unit in vitals.items():
                                parts = vital_value_with_unit.split()
                                value = parts[0] if parts else vital_value_with_unit
                                unit = " ".join(parts[1:]) if len(parts) > 1 else ""
                                vitals_list.append({
                                    "vital_name": vital_name_key,
                                    "vital_value": value,
                                    "vital_unit": unit
                                })

                    # Handle individual vital fields
                    elif vital_name and vital_value:
                        vitals_list.append({
                            "vital_name": vital_name,
                            "vital_value": vital_value,
                            "vital_unit": vital_unit or ""
                        })
                    else:
                        return {
                            "error": "Either vitals dict or individual vital fields required",
                            "guidance": "Provide vitals as dict like {'Weight': '70 kg', 'BP': '120/80 mmHg'} OR individual fields (vital_name, vital_value, vital_unit)."
                        }

                    if not vitals_list:
                        return {
                            "error": "No valid vitals data provided",
                            "guidance": "Check your vitals format. Use getPracticeInfo(info_type='vitals') to see available vital types."
                        }

                    # Build the vitals entry — link to encounter if provided, otherwise use entry_date (defaulting to today)
                    vitals_entry: Dict[str, Any] = {"vitals": vitals_list}
                    if encounter_id:
                        vitals_entry["encounter_id"] = encounter_id
                    else:
                        vitals_entry["entry_date"] = (entry_date or date.today()).isoformat()

                    response = await client.post(f"/patients/{patient_id}/vitals", data=[vitals_entry])

                    if response.get("vital_entries"):
                        recorded_vitals = [v["vital_name"] for v in vitals_list]
                        context_label = f"encounter {encounter_id}" if encounter_id else "today's visit"
                        response["guidance"] = f"Vitals recorded successfully: {', '.join(recorded_vitals)}. These are now part of the patient's clinical record for {context_label}."
                    else:
                        response["guidance"] = "Vitals recording failed. Verify vital names match practice standards. Use getPracticeInfo(info_type='vitals') for valid vital types."

                    return strip_empty_values(response)
                    
                case "update":
                    if not record_id:
                        return {
                            "error": "record_id required for updates",
                            "guidance": "Use action='list' to find the vital record_id first."
                        }
                    
                    # Build vitals list for update
                    vitals_list = []

                    if vitals:
                        if isinstance(vitals, list):
                            # List of VitalEntry — supports duplicate vital names
                            vitals_list = [
                                {"vital_name": v.vital_name, "vital_value": v.vital_value, "vital_unit": v.vital_unit}
                                for v in vitals
                            ]
                        else:
                            # Dict format — parse "value unit" strings (legacy)
                            for vital_name_key, vital_value_with_unit in vitals.items():
                                parts = vital_value_with_unit.split()
                                value = parts[0] if parts else vital_value_with_unit
                                unit = " ".join(parts[1:]) if len(parts) > 1 else ""
                                vitals_list.append({
                                    "vital_name": vital_name_key,
                                    "vital_value": value,
                                    "vital_unit": unit
                                })
                    
                    # Handle individual vital fields
                    elif vital_name and vital_value:
                        vitals_list.append({
                            "vital_name": vital_name,
                            "vital_value": vital_value,
                            "vital_unit": vital_unit or ""
                        })
                    else:
                        return {
                            "error": "Either vitals dict or individual vital fields required for update",
                            "guidance": "Provide vitals as dict like {'Weight': '70 kg', 'BP': '120/80 mmHg'} OR individual fields (vital_name, vital_value, vital_unit)."
                        }
                    
                    if not vitals_list:
                        return {
                            "error": "No valid vitals data provided for update",
                            "guidance": "Check your vitals format. Use getPracticeInfo(info_type='vitals') to see available vital types."
                        }
                    
                    # Build update data structure as per API specification
                    update_data = {
                        "vitals": vitals_list
                    }
                    
                    # Add encounter_id if provided (optional for vitals part of an encounter)
                    if encounter_id:
                        update_data["encounter_id"] = encounter_id
                    
                    response = await client.put(f"/patients/{patient_id}/vitals/{record_id}", data=update_data)
                    
                    if response.get("vital_entries"):
                        updated_vitals = [v["vital_name"] for v in vitals_list]
                        response["guidance"] = f"Vital record {record_id} updated successfully: {', '.join(updated_vitals)}. The corrected vital signs are now in the patient's record."
                    else:
                        response["guidance"] = "Vital update failed. Verify the record_id exists and the new values are valid."
                    
                    return strip_empty_values(response)
                
                    
        except Exception as e:
            logger.error(f"Error in managePatientVitals: {e}")
            return {
                "error": str(e),
                "guidance": f"Vitals {action} failed. Ensure patient_id and encounter_id are valid. Use getPracticeInfo(info_type='vitals') to verify vital naming conventions."
            }

# Real CharmHealth backend enums for route/dose_form/dosage_unit (confirmed against
# security-api-charts.xml's drugRoute/drugDoseForm/drugDosageUnit regexes) — the real API
# rejects anything outside these sets, so validating here catches a bad value before the call.
DRUG_ROUTES = (
    "buccal", "compounding", "enteral", "extra-amniotic", "implant", "inhalation", "injectable",
    "intra-amniotic", "intra-articular", "intrabiliary", "intradermal", "intralymphatic",
    "intramuscular", "intraocular", "intraperitoneal", "intrapleural", "intrathecal",
    "intratracheal", "intrauteral", "intravenous", "intravesical", "intravitreal", "irrigation",
    "mucous membrane", "nasal", "ophthalmic", "oral", "oral and injectable", "oral and rectal",
    "oral and topical", "oral transmucosal", "otic", "parenteral", "percutaneous", "rectal",
    "spinal", "subcutaneous", "sublingual", "topical", "transdermal", "transurethral", "vaginal",
)

DRUG_DOSE_FORMS = (
    "aerosol", "aerosol powder", "aerosol with adapter", "bar", "capsule",
    "capsule, extended release", "concentrate", "cream", "cream with applicator", "crystal",
    "delayed release capsule", "delayed release tablet", "device", "disintegrating strip",
    "dispersion", "dressing", "drops", "elixir", "emulsion", "enema", "enteric coated tablet",
    "film", "film, extended release", "foam", "foam with applicator", "gas", "gel",
    "gel forming solution", "gel with applicator", "gelcap", "granule",
    "granule for reconstitution", "granule, effervescent", "granule, enteric coated",
    "granule, extended release", "gum", "implant", "injection", "insert", "kit", "liquid",
    "liquid, extended release", "lotion", "lozenge", "oil", "ointment", "ointment w/applicator",
    "pad", "paste", "powder", "powder for injection", "powder for injection, extended release",
    "powder for reconstitution", "powder for reconstitution, delayed release",
    "powder for reconstitution, extended release", "ring", "shampoo", "soap", "solution",
    "sponge", "spray", "stick", "suppository", "suspension", "suspension, extended release",
    "swab", "syrup", "tablet", "tablet, chewable", "tablet, chewable, extended release",
    "tablet, coated particles", "tablet, disintegrating", "tablet, disintegrating, extended release",
    "tablet, dispersible", "tablet, effervescent", "tablet, extended release", "tablet, soluble",
    "tampon", "tape", "test", "tincture", "wafer",
)

# "mg/gk" (not "mg/kg") below looks like a transposition typo — it isn't. Re-verified
# character-for-character against the real backend's drugDosageUnit regex
# (security-api-charts.xml): the real API genuinely only accepts "mg/gk", not "mg/kg",
# despite every sibling weight-based unit here (mcg/kg, mEq/kg, units/kg) following the
# /kg pattern. This looks like a bug in CharmHealth's own enum, not ours — "fixing" it to
# "mg/kg" here would make this tool reject the value the real API accepts and accept the
# value it doesn't. Left as "mg/gk" deliberately; don't change without re-confirming
# against that XML directly, not just eyeballing the pattern mismatch.
DRUG_DOSAGE_UNITS = (
    "tablet(s)", "capsule(s)", "ml", "application", "spray(s)", "mg", "mcg", "gram", "drop(s)",
    "teaspoon", "tablespoon", "spray", "unit(s)", "IU", "puff(s)", "mg/g", "mg/ml", "mg/gk",
    "mg/m2", "mcg/kg", "mcg/m2", "mEq", "mEq/kg", "Tbsp", "tsp", "inhalation(s)", "neb(s)",
    "gtt(s)", "supp(s)", "applicatorful", "cartridge(s)", "cloth(s)", "device(s)", "kit(s)", "L",
    "lozenge(s)", "mask(s)", "ng", "pack(s)", "packet(s)", "pad", "patch(es)", "piece(s)",
    "ring(s)", "strip(s)", "system(s)", "troche(s)", "vial(s)", "units/kg", "units/m2", "wafer(s)",
)


def _normalize_drug_enum(value: Optional[str], valid_values: tuple, field_name: str) -> Optional[str]:
    """Case-fold-match `value` against `valid_values` and return the canonical
    (correctly-cased) entry. These params used to be typed `Literal[...]`,
    which made FastMCP's protocol-level schema check reject a title-cased
    value (e.g. route="Oral") before the function body — and its
    {"error": ..., "guidance": ...} convention — ever ran. Every value in
    these tuples is lowercase and models naturally emit title case, so that
    was the likely path, not a corner case. Doing the validation here
    instead, case-insensitively, catches the same genuinely-invalid values
    without breaking the common title-case call."""
    if value is None:
        return None
    for candidate in valid_values:
        if candidate.casefold() == value.casefold():
            return candidate
    raise ValueError(f"{field_name}='{value}' is not a valid CharmHealth catalog value")


# CH-2443 made it possible to reach a medication on page 2+ via action="list",
# but update/discontinue below only ever fetched page 1 (50 rows) when looking
# up a record by id — a medication the caller just found via page=2 would
# come back "not found" here. Walks pages until the id turns up or the EHR
# reports no more (page_context.has_more_page), per-call, same as the list
# action's own truncation check. max_pages caps it at 1,000 rows so a bad
# record_id can't spin forever; no real patient has anywhere near that many
# medications, so the cap should never actually bind.
#
# Each page's GET is checked with get_error_response() (CH-2081) before its
# rows are searched — a failed page must stop the walk and surface the error,
# not be read as "this page had no match, keep paging" or "no more pages".
async def _find_medication_by_id(
    client: CharmHealthAPIClient,
    patient_id: str,
    record_id: str,
    *,
    verify_guidance: Optional[str] = None,
    max_pages: int = 20,
) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Returns (medication, error). When error is not None, return it immediately."""
    page = 1
    while page <= max_pages:
        resp = await client.get(f"/patients/{patient_id}/medications", params={"page": page})
        if (err := get_error_response(resp, "medication", record_id, verify_guidance=verify_guidance)):
            return None, err
        meds = resp.get("medications", [])
        match = next((m for m in meds if str(m.get("patient_medication_id")) == str(record_id)), None)
        if match:
            return match, None
        page_context = resp.get("page_context") or {}
        has_more = str(page_context.get("has_more_page", "")).strip().lower() == "true"
        if not has_more:
            return None, None
        page += 1
    return None, None


def _matches_supplement(s: Any, record_id: str) -> bool:
    return isinstance(s, dict) and str(
        s.get("patient_supplement_id") or s.get("supplement_id")
    ) == str(record_id)


async def _read_supplement(
    client: CharmHealthAPIClient, patient_id: str, record_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Read one supplement before an update. Returns (record, error).

    Tries the single-record read first, whose template returns every field the
    update writes, under `patient_supplements`. Falls back to the patient's
    supplement list (key `supplements`), which the tool used before CH-2274 —
    walking every page via `_find_supplement_by_id`, not just the first,
    since action='list' can point a caller at a record on page 2+ (CH-2444)
    and this lookup must be able to find it too. Neither key has been
    confirmed live yet. A failed list read comes back as the error, so a 4xx
    or 500 isn't reported as "not found"; (None, None) means the read worked
    and no supplement matched.
    """
    single = await client.get(f"/patients/{patient_id}/supplements/{record_id}")
    if isinstance(single, dict) and not single.get("error"):
        for key in ("patient_supplements", "supplements"):
            found = next((s for s in single.get(key) or [] if _matches_supplement(s, record_id)), None)
            if found is not None:
                return found, None
    return await _find_supplement_by_id(
        client, patient_id, record_id,
        verify_guidance="This fetches by patient_id, so a 4xx usually means a bad patient_id, not a bad supplement record_id. Verify the patient_id with findPatients(), then action='list' to recheck the supplement.",
    )


def _active_flag_to_status(value: Any) -> Optional[str]:
    """Turn a read's status into the update's "Active"/"Inactive".

    Some EHR reads return the IS_ACTIVE column as-is (true/false), others as
    the word. Anything unrecognized is treated as unknown, not guessed.
    """
    s = str(value).strip().casefold() if value is not None else ""
    if s in {"true", "1", "active"}:
        return "Active"
    if s in {"false", "0", "inactive"}:
        return "Inactive"
    return None


def _supplement_carry_over(s: Dict[str, Any]) -> Dict[str, Any]:
    """Map a supplement read to the update's field names.

    `SupplementsBeanImpl.updatePatientSupplement` writes nearly every column on
    update and stores empty for anything not sent. Without strength and dose
    form it even re-points the record to a different catalog entry made from
    the name alone. So everything the read returns is carried over, except:

    - start and end date: the EHR keeps them when they aren't sent;
    - encounter_id: sending it makes the EHR overwrite the start date with that
      encounter's date.

    FullScript and MedPax supplements' partner fields aren't carried over.
    """
    def text(key: str) -> Optional[str]:
        v = s.get(key)
        return str(v) if v is not None and str(v).strip() else None

    def number(key: str) -> Optional[int]:
        v = text(key)
        try:
            return int(float(v)) if v is not None else None
        except ValueError:
            return None

    return {
        "supplement_name": text("supplement_name"),
        "strength": text("strength"),
        "dose_form": text("dosage_form") or text("dose_form"),
        "supplement_type": text("supplement_type"),
        "manufacturer_id": text("manufacturer_id"),
        "dosage": text("dosage"),
        "dosage_unit": text("dosage_unit"),
        "frequency": text("frequency"),
        "intake_type": text("intake_type"),
        "status": _active_flag_to_status(s.get("status")),
        "route": text("route"),
        "duration_in_days": number("duration_in_days"),
        "duration_in_type": text("duration_in_type"),
        "weaning_schedule": text("weaning_schedule"),
        "comments": text("comments"),
        "preparation": text("preparation"),
        "refills": number("refills"),
        "quantity": number("dispense_quantity"),
        "facility_id": text("facility_id"),
    }


# CH-2444 made it possible to reach a supplement on page 2+ via action="list"
# (same generic-engine pagination the medication branch above already handles
# for update/discontinue) — the lookups below only ever fetched page 1 before
# this helper. Mirrors _find_medication_by_id's page walk, including its
# get_error_response() check (CH-2444 review) — a failed page must stop the
# walk and surface the error, not be read as "this page had no match".
async def _find_supplement_by_id(
    client: CharmHealthAPIClient,
    patient_id: str,
    record_id: str,
    *,
    verify_guidance: Optional[str] = None,
    max_pages: int = 20,
) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Returns (supplement, error). When error is not None, return it immediately."""
    page = 1
    while page <= max_pages:
        resp = await client.get(f"/patients/{patient_id}/supplements", params={"page": page})
        if (err := get_error_response(resp, "supplement", record_id, verify_guidance=verify_guidance)):
            return None, err
        supps = resp.get("supplements", [])
        match = next(
            (s for s in supps if str(s.get("supplement_id") or s.get("patient_supplement_id")) == str(record_id)),
            None,
        )
        if match:
            return match, None
        if not page_has_more(resp):
            return None, None
        page += 1
    return None, None


@clinical_data_mcp.tool(app=True)
@with_tool_metrics()
async def managePatientDrugs(
    action: Literal["add", "prescribe", "update", "discontinue", "list"],
    patient_id: str,
    substance_type: Literal["medication", "supplement", "vitamin"] = "medication",
    record_id: Optional[str] = None,
    patient_medication_id: Optional[str] = None,  # alias: this tool's own "list" output names a medication row's id this way, not record_id (CH-1954 tracker #5)
    patient_supplement_id: Optional[str] = None,  # alias: same, for substance_type="supplement"/"vitamin" rows

    # Common drug fields
    drug_name: Optional[str] = None,
    dosage: Optional[str] = None,
    strength: Optional[str] = None,
    frequency: Optional[str] = None,
    directions: Optional[str] = None,
    refills: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    # No default: on update, a missing status keeps the current one (CH-2274).
    # add/prescribe treat a missing status as "active".
    status: Optional[Literal["active", "inactive"]] = None,
    encounter_id: Optional[str] = None,

    # Additional supplement fields
    route: Optional[str] = None,
    dose_form: Optional[str] = None,
    dosage_unit: Optional[str] = None,
    quantity: Optional[int] = None,
    intake_type: Optional[str] = None,
    comments: Optional[str] = None,
    weaning_schedule: Optional[str] = None,
    substitute_generic: Optional[bool] = None,
    manufacturing_type: Optional[str] = None,

    # Workflow fields
    check_allergies: Optional[bool] = True,

    # List filters
    status_filter: Optional[Literal["active", "inactive"]] = None,
    limit: Optional[int] = None,
    page: Optional[int] = None,
    per_page: Optional[int] = None,

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient drugs and supplements.

    <usecase>
    Unified drug management for medications, supplements, and vitamins - prescribe medications, 
    document supplements, manage drug interactions. Includes automatic allergy checking and 
    comprehensive drug safety workflow for optimal patient care.
    </usecase>
    
    <instructions>
    Actions:
    - "add": Log a drug (medication/supplement/vitamin) the patient takes — no encounter tie required. Requires drug_name, directions for medications; drug_name, dosage for supplements.
    - "prescribe": Same as "add" but for medication only, and REQUIRES encounter_id — this is what actually marks it as a prescription written during a visit rather than a medication-history log entry. Use this, not "add", when a clinician is writing a new prescription during an encounter. There is no lookup action here to discover real catalog values (drug_details_id, generic_drug_id, etc.) — the practice's drug-catalog lookup endpoint (GET /drug/search) requires an OAuth scope this app's credentials don't carry, confirmed via live testing, not fixable from this tool. drug_name is plain free text; a bad/unmatched name may be rejected by the real API as a catalog mismatch — that's expected, not a bug here.
    - "update": Modify existing prescription (requires record_id + fields to change). IMPORTANT: drug name and strength CANNOT be changed via update — use discontinue + add instead. Updatable fields: directions, dispense, refills, status. For supplements and vitamins, pass only the fields that change; the rest keep their current values. Leaving status out keeps the current status, so updating a discontinued drug doesn't reactivate it. A field can't be cleared through this tool.
    - "discontinue": Stop drug (requires record_id)
    - "list": Show all patient drugs by type (filter by substance_type, optionally filter by status)
    
    Substance Types:
    - "medication": Prescription drugs (requires directions, refills)
    - "supplement": OTC supplements/vitamins (requires dosage as integer)
    - "vitamin": Specific vitamins (requires dosage as integer)
    
    Safety: Automatically checks allergies before prescribing unless check_allergies=False
    List filters:
    - status_filter: e.g., status_filter="active"
    - limit: e.g., limit=25
    - page / per_page: the EHR paginates medications and supplements server-side (medications: 50 rows/page default via a hand-written range; supplements: 50 rows/page default via the generic report engine); per_page must be 1-100, page must be 1 or greater. A list result carries list_truncated — when it is true the patient has MORE items than the ones returned, and the counts in the guidance describe the returned page, NOT the patient's total. Pass page=2, page=3, ... to read the rest before drawing any conclusion about the patient's complete list (e.g. interaction or duplicate-therapy checks for medications); dedupe combined pages by patient_medication_id first, since adjacent pages are not guaranteed not to overlap. per_page raises the page size.
    For medications: Use clear directions like "Take 1 tablet by mouth twice daily with food". comments is NOT supported for medications (confirmed live — the API rejects it); it's silently dropped with a WARNING in guidance if provided. Use directions or managePatientNotes() instead.
    For supplements: Provide dosage as integer (e.g., 5) and use strength for units (e.g., "500mg")
    route/dose_form/dosage_unit must be one of CharmHealth's fixed catalog values (e.g. route="oral", dose_form="tablet", dosage_unit="mg") — invalid values are rejected before the API is called.
    quantity sets the dispense amount for a medication (e.g. quantity=90 for "dispense 90 tablets"); defaults to a 30-day supply if omitted.
    substitute_generic (medication add/prescribe only) defaults to True (pharmacist may substitute a generic equivalent) — pass False for a dispense-as-written / non-substitutable prescription. manufacturing_type defaults to "Manufactured" — pass "Compounded" for a compounded drug (value forwarded as-is, not validated against a catalog).

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        record_id: Identifies one specific drug/supplement record, for "update"/"discontinue" only — the value of that row's own "record_id" field from this tool's "list" output. Never reuse an encounter_id or another tool's record_id here.
        patient_medication_id: Same purpose as record_id, for substance_type="medication" — this tool's own "list" output actually names a medication row's id "patient_medication_id", not "record_id"; pass whichever one you read off the row, they're equivalent.
        patient_supplement_id: Same purpose as record_id, for substance_type="supplement"/"vitamin" rows.
        encounter_id: Identifies the encounter a "prescribe" is written during — from manageEncounter()'s own output. Not interchangeable with record_id.
    """
    auth = resolve_auth("managePatientDrugs")
    record_id = record_id or patient_medication_id or patient_supplement_id

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            # Safety check: Review allergies before prescribing. Built here (once,
            # before the match) and prepended to the success guidance below —
            # NOT logged with allergen names, which are PHI. The log line stays
            # a count only; the actual allergy detail belongs in the tool
            # response the calling clinician/agent sees, not the server log.
            allergy_warning = None
            if action in ("add", "prescribe") and check_allergies:
                allergy_response = await client.get(f"/patients/{patient_id}/allergies")
                if allergy_response.get("allergies"):
                    allergies = allergy_response["allergies"]
                    if allergies and substance_type == "medication":
                        allergy_names = [a.get("allergen", "Unknown") for a in allergies[:3]]
                        allergy_warning = f"WARNING: Patient has {len(allergies)} documented allergies: " + ", ".join(allergy_names)
                        if len(allergies) > 3:
                            allergy_warning += f" and {len(allergies) - 3} more"
                        allergy_warning += ". Review before prescribing."
                        logger.warning(f"managePatientDrugs: {len(allergies)} documented allergies found for patient — see response guidance for detail")
            
            match action:
                case "list":
                    if substance_type in ["medication"]:
                        # /patients/{id}/medications paginates server-side, defaulting to
                        # 50 rows per page, via a Range built by hand in
                        # PatientsAPIUtil.fetchPatientMedications (PatientsAPIUtil.java:4904
                        # in charm-charmehr) — it over-fetches one row and reports
                        # page_context.has_more_page on every response. That is this
                        # endpoint's OWN logic, not the generic ReportSelectQuery engine
                        # driven by <PageContext> in APIRequestByGet.xml that allergies /
                        # supplements / quicknotes / recalls go through: different defaults,
                        # no shared row cap. Don't assume parity between the two.
                        #
                        # Both params go to the EHR unvalidated otherwise. A per_page=0 in
                        # particular comes back as medications: [] with has_more_page "true" —
                        # since list_truncated/guidance are only built in the non-empty branch
                        # below, that silently reads as "patient has no medications" instead of
                        # the truncation it actually is (Vibhu, PR #46 review).
                        if page is not None and page < 1:
                            return {
                                "error": f"page={page} is not valid",
                                "guidance": "page must be 1 or greater.",
                            }
                        if per_page is not None and not (1 <= per_page <= 100):
                            return {
                                "error": f"per_page={per_page} is not valid",
                                "guidance": "per_page must be between 1 and 100.",
                            }
                        list_params: Dict[str, Any] = {}
                        if page is not None:
                            list_params["page"] = page
                        if per_page is not None:
                            list_params["per_page"] = per_page
                        response = await client.get(f"/patients/{patient_id}/medications", params=list_params)
                        if (reason := read_failure(response)) is not None:
                            return failed_read_result("this patient's medications", reason)
                        meds = response.get("medications") or []
                        # The size of THIS PAGE, not the patient's medication total —
                        # the EHR sends no grand total. Kept under its existing name for
                        # wire compatibility; list_truncated below is what a caller
                        # should branch on.
                        total_count = len(meds)

                        wrappers = []
                        for m in meds:
                            derived_status = "active" if m.get("is_active") else "inactive"
                            wrappers.append({**(m or {}), "_orig": m, "status": derived_status})

                        filters: Dict[str, Any] = {}
                        if status_filter:
                            filters["status"] = status_filter

                        filtered = filter_items(wrappers, filters=filters or None, limit=limit)
                        response["medications"] = [w.get("_orig", w) for w in filtered["items"]]
                        response["total_count"] = total_count
                        response["filtered_count"] = filtered["filtered_count"]

                        active_meds = [med for med in response["medications"] if med.get("is_active")]
                        med_count = len(response["medications"])
                        # Computed unconditionally so list_truncated is always present,
                        # even on an empty page (CH-2444 review).
                        truncated = set_list_truncated(
                            response,
                            response,
                            returned=med_count,
                            fetched=filtered["filtered_count"],
                        )
                        _api_has_more = page_has_more(response)
                        _limit_dropped = filtered["filtered_count"] > med_count

                        if med_count > 0:
                            guidance = (
                                f"Showing {len(response['medications'])} of {total_count} medications on this page;"
                                f" {filtered['filtered_count']} match the provided filters"
                                f" ({len(active_meds)} active in returned list)."
                            )
                            if truncated:
                                guidance = build_truncation_warning(
                                    guidance, "medications", api_has_more=_api_has_more,
                                    limit_dropped=_limit_dropped, page=page,
                                )
                                guidance += (
                                    " Do not state a medication count or rule out an interaction/duplicate therapy from"
                                    " this page alone. If you combine rows across pages, dedupe by patient_medication_id"
                                    " first — adjacent pages are not guaranteed not to overlap."
                                )
                            guidance += " Check managePatientAllergies() before prescribing new drugs."
                        else:
                            # Empty result here isn't always "patient has no medications" —
                            # page > 1 past the last page, or status_filter removing every
                            # row, both land here too (CH-2444 review, Vibhu).
                            guidance = build_empty_page_guidance(
                                "medications", total_count=total_count, filtered_count=filtered["filtered_count"],
                                page=page, api_has_more=_api_has_more, limit=limit,
                                none_documented_msg=(
                                    "No medications documented. Check managePatientAllergies() before"
                                    " prescribing new drugs."
                                ),
                            )
                        response["guidance"] = guidance
                    else:
                        # /patients/{id}/supplements paginates server-side via the
                        # generic ReportSelectQuery engine, defaulting to 50 rows/page,
                        # and writes page_context.has_more_page on every response —
                        # same engine allergies/quicknotes/recalls use, NOT the
                        # hand-written Range the medication branch above uses.
                        list_params = {}
                        if page is not None:
                            list_params["page"] = page
                        if per_page is not None:
                            list_params["per_page"] = per_page
                        response = await client.get(f"/patients/{patient_id}/supplements", params=list_params)
                        if (reason := read_failure(response)) is not None:
                            return failed_read_result("this patient's supplements", reason)
                        supps = response.get("supplements") or []
                        total_count = len(supps)

                        # Canonical display-name field (additive,
                        # J13/CH-695): supplements use supplement_name
                        # instead of drug_name — cortex's entity-cache
                        # convention only looks for drug_name for this
                        # entity type, so expose it here too rather than
                        # teaching cortex a second field name.
                        for s in supps:
                            if isinstance(s, dict) and "supplement_name" in s:
                                s.setdefault("drug_name", s["supplement_name"])

                        wrappers = []
                        for s in supps:
                            derived_status = str((s or {}).get("status", "")).casefold()
                            wrappers.append({**(s or {}), "_orig": s, "status": derived_status})

                        filters: Dict[str, Any] = {}
                        if status_filter:
                            filters["status"] = str(status_filter).casefold()

                        filtered = filter_items(wrappers, filters=filters or None, limit=limit)
                        response["supplements"] = [w.get("_orig", w) for w in filtered["items"]]
                        response["total_count"] = total_count
                        response["filtered_count"] = filtered["filtered_count"]

                        active_supps = [s for s in response["supplements"] if str(s.get("status", "")).casefold() == "active"]
                        supp_count = len(response["supplements"])
                        # Computed unconditionally so list_truncated is always present,
                        # even on an empty page (CH-2444 review).
                        truncated = set_list_truncated(
                            response,
                            response,
                            returned=supp_count,
                            fetched=filtered["filtered_count"],
                        )
                        _api_has_more = page_has_more(response)
                        _limit_dropped = filtered["filtered_count"] > supp_count

                        if supp_count > 0:
                            guidance = (
                                f"Showing {total_count} supplements on this page; {filtered['filtered_count']} match the provided filters"
                                f" ({len(active_supps)} active in returned list)."
                            )
                            if truncated:
                                guidance = build_truncation_warning(
                                    guidance, "supplements", api_has_more=_api_has_more,
                                    limit_dropped=_limit_dropped, page=page,
                                )
                            guidance += " Use action='add' to document new supplements."
                        else:
                            # Empty result here isn't always "patient has no supplements" —
                            # page > 1 past the last page, or status_filter removing every
                            # row, both land here too (CH-2444 review).
                            guidance = build_empty_page_guidance(
                                "supplements", total_count=total_count, filtered_count=filtered["filtered_count"],
                                page=page, api_has_more=_api_has_more, limit=limit,
                                none_documented_msg=(
                                    "No supplements/vitamins documented. Use action='add' to document new supplements."
                                ),
                            )
                        response["guidance"] = guidance

                    # From substance_type, not the payload: strip_empty_values
                    # drops an empty supplements list, so a patient with none
                    # would otherwise be shown "No medications on the chart."
                    widget_type = "medication_list" if substance_type == "medication" else "supplement_list"
                    return app_result(strip_empty_values(response), widget_type)

                case "add" | "prescribe":
                    if substance_type == "medication":
                        # Prescription medication
                        required = [drug_name, directions]
                        if not all(required):
                            return {
                                "error": "Missing required fields for medication",
                                "guidance": "For medications, provide: drug_name and directions. Example: drug_name='Lisinopril 10mg', directions='Take 1 tablet by mouth once daily'. Check allergies first with managePatientAllergies()."
                            }
                        if action == "prescribe" and not encounter_id:
                            return {
                                "error": "encounter_id required for action='prescribe'",
                                "guidance": "A prescription must be tied to the visit it was written during — pass the current encounter_id. To log a medication the patient already takes outside of a visit, use action='add' instead."
                            }

                        if refills is not None and not re.fullmatch(r"[0-9]{1,2}|PRN|-1", str(refills)):
                            return {
                                "error": f"refills='{refills}' is not valid",
                                "guidance": "refills must be a 1-2 digit number (e.g. '3'), 'PRN', or '-1' (unlimited), per CharmHealth's documented pattern."
                            }

                        try:
                            route = _normalize_drug_enum(route, DRUG_ROUTES, "route")
                            dose_form = _normalize_drug_enum(dose_form, DRUG_DOSE_FORMS, "dose_form")
                            dosage_unit = _normalize_drug_enum(dosage_unit, DRUG_DOSAGE_UNITS, "dosage_unit")
                        except ValueError as e:
                            return {"error": str(e), "guidance": "Use one of CharmHealth's fixed catalog values for this field (matching is case-insensitive) — see the tool's <instructions> for examples."}

                        med_data = [{
                            "drug_name": drug_name,
                            "is_active": status != "inactive",
                            "directions": directions,
                            "dispense": float(quantity) if quantity is not None else 30.0,  # Default 30-day supply
                            "refills": refills or "0",
                            "substitute_generic": True if substitute_generic is None else substitute_generic,
                            "manufacturing_type": manufacturing_type or "Manufactured"
                        }]

                        if strength:
                            med_data[0]["strength_description"] = strength
                        if route:
                            med_data[0]["route"] = route
                        if dose_form:
                            med_data[0]["dose_form"] = dose_form
                        if dosage_unit:
                            med_data[0]["dosage_unit"] = dosage_unit
                        if start_date:
                            med_data[0]["start_date"] = start_date.isoformat()
                        if end_date:
                            med_data[0]["stop_date"] = end_date.isoformat()
                        if encounter_id:
                            med_data[0]["encounter_id"] = int(encounter_id)
                        # CONFIRMED LIVE (2026-08-27) against the real sandbox: "comments"
                        # is not a field on this endpoint — fails the ENTIRE add/prescribe
                        # call with HTTP 400 "Extra key found in JSON" (throwallerrors="true"),
                        # not a silent drop. "internal_comments" — the field this repo's
                        # checked-out security-api-charts.xml shows for addEHRMedicationJSON —
                        # was tried next and ALSO rejected with the identical error against
                        # this live tenant, so that checkout doesn't match what's actually
                        # deployed here. Rather than keep guessing field names against a real
                        # clinical write, comments is dropped entirely for medications (still
                        # honored for supplements/vitamins, a different endpoint, unaffected)
                        # — the caller is told rather than hitting a confusing 400.
                        comments_dropped = bool(comments)

                        response = await client.post(f"/patients/{patient_id}/medications", data=med_data)

                        if response.get("medications"):
                            verb = "prescribed" if action == "prescribe" else "added"
                            guidance = f"Medication '{drug_name}' {verb} successfully. Monitor for allergic reactions and drug interactions. Use reviewPatientHistory() to see all current medications."
                            if allergy_warning:
                                guidance = f"{allergy_warning} {guidance}"
                            if comments_dropped:
                                guidance += (
                                    " WARNING: comments was provided but NOT sent — this field "
                                    "isn't supported on medication add/prescribe (confirmed live; "
                                    "the API rejects it). Document this detail elsewhere, e.g. "
                                    "directions or a clinical note via managePatientNotes()."
                                )
                            response["guidance"] = guidance

                    elif action == "prescribe":
                        return {
                            "error": "action='prescribe' only applies to substance_type='medication'",
                            "guidance": "Supplements/vitamins aren't prescriptions — use action='add' with substance_type='supplement' or 'vitamin' instead."
                        }

                    else:
                        # Supplement/vitamin
                        required = [drug_name, dosage]
                        if not all(required):
                            return {
                                "error": "Missing required fields for supplement",
                                "guidance": "For supplements/vitamins, provide: drug_name and dosage. Example: drug_name='Vitamin D3', dosage=5 (as integer)"
                            }
                        
                        # Ensure dosage is an integer as required by API
                        try:
                            dosage_int = int(dosage) if isinstance(dosage, str) else dosage
                        except (ValueError, TypeError):
                            return {
                                "error": "Dosage must be a valid integer",
                                "guidance": "Provide dosage as an integer value (e.g., dosage=5, not dosage='5mg'). Use strength field for units like 'mg' or 'IU'."
                            }
                        
                        supplement_data = [{
                            "supplement_name": drug_name,
                            "dosage": dosage_int,
                            "supplement_type": "Manufactured",
                            "status": status.title() if status else "Active"
                        }]
                        
                        # Add optional fields only if provided
                        if strength:
                            supplement_data[0]["strength"] = strength
                        if start_date:
                            supplement_data[0]["start_date"] = start_date.isoformat()
                        if end_date:
                            supplement_data[0]["end_date"] = end_date.isoformat()
                        if frequency:
                            supplement_data[0]["frequency"] = frequency
                        if intake_type:
                            supplement_data[0]["intake_type"] = intake_type
                        if refills:
                            supplement_data[0]["refills"] = int(refills) if isinstance(refills, str) else refills
                        if route:
                            supplement_data[0]["route"] = route
                        if dose_form:
                            supplement_data[0]["dose_form"] = dose_form
                        if dosage_unit:
                            supplement_data[0]["dosage_unit"] = dosage_unit
                        if quantity is not None:
                            supplement_data[0]["quantity"] = int(quantity) if isinstance(quantity, str) else quantity
                        if comments:
                            supplement_data[0]["comments"] = comments
                        if weaning_schedule:
                            supplement_data[0]["weaning_schedule"] = weaning_schedule
                        if encounter_id:
                            supplement_data[0]["encounter_id"] = int(encounter_id) if isinstance(encounter_id, str) else encounter_id
                        if directions:  # Use directions as comments if no explicit comments provided
                            if not comments:
                                supplement_data[0]["comments"] = directions
                        
                        response = await client.post(f"/patients/{patient_id}/supplements", data=supplement_data)

                        if response.get("supplements"):
                            for s in response["supplements"]:
                                if isinstance(s, dict) and "supplement_name" in s:
                                    s.setdefault("drug_name", s["supplement_name"])
                            response["guidance"] = f"Supplement '{drug_name}' documented successfully. This will appear in the patient's medication list for reference during prescribing."
                    
                    return strip_empty_values(response)
                    
                case "update":
                    if not record_id:
                        return {
                            "error": "record_id required for updates",
                            "guidance": "Use action='list' to find the medication/supplement record_id first."
                        }

                    if substance_type == "medication":
                        # GET current record to preserve required fields the API mandates on
                        # every PUT. Walks every page, not just the first — action="list" can
                        # point a caller at a record on page 2+ (CH-2443), and this lookup must
                        # be able to find it too.
                        current_med, lookup_error = await _find_medication_by_id(
                            client, patient_id, record_id,
                            verify_guidance="This fetches by patient_id, so a 4xx usually means a bad patient_id, not a bad medication record_id. Verify the patient_id with findPatients(), then action='list' to recheck the medication.",
                        )
                        if lookup_error:
                            return lookup_error
                        if not current_med:
                            return {
                                "error": f"Medication record {record_id} not found",
                                "guidance": "Use action='list' to verify the record_id exists for this patient."
                            }

                        if drug_name or strength:
                            return {
                                "error": "Drug name and strength cannot be changed via update — these are catalog fields set at prescribing time.",
                                "guidance": "To change the drug or strength, use action='discontinue' on the current record, then action='add' to prescribe the new drug/strength."
                            }

                        # Build payload with all API-required fields, then overlay changes
                        # NOTE: PUT /medications/{id} only accepts: is_active, directions, dispense, refills,
                        # substitute_generic, manufacturing_type, and optional start_date/stop_date/dispense_unit/route/note_to_pharmacy
                        _dispense = current_med.get("dispense")
                        update_data: Dict[str, Any] = {
                            "is_active": current_med.get("is_active", True),
                            "directions": current_med.get("directions", ""),
                            "dispense": float(_dispense) if _dispense not in (None, "") else 30.0,
                            "refills": str(current_med.get("refills", "0")),
                            "substitute_generic": current_med.get("substitute_generic", False),
                            "manufacturing_type": current_med.get("manufacturing_type", "Manufactured"),
                        }
                        _enc_id = current_med.get("encounter_id")
                        if _enc_id:
                            update_data["encounter_id"] = int(_enc_id)
                        if directions:
                            update_data["directions"] = directions
                        if refills:
                            update_data["refills"] = refills
                        if status:
                            update_data["is_active"] = status == "active"

                        response = await client.put(f"/patients/{patient_id}/medications/{record_id}", data=update_data)

                        if response.get("medications"):
                            response["guidance"] = f"Medication {record_id} updated successfully. Changes are now active in the patient's medication profile."
                    else:
                        # The EHR rewrites the whole supplement on update and
                        # empties what isn't sent (CH-2274). Read it and carry
                        # the rest over — walking every page, not just the
                        # first (CH-2444), since action='list' can point a
                        # caller at a record on page 2+.
                        current_supp, err = await _read_supplement(client, patient_id, record_id)
                        if err:
                            return err
                        if current_supp is None:
                            return {
                                "error": f"Supplement record {record_id} not found; nothing was changed.",
                                "guidance": "Use action='list' to verify the record_id exists for this patient."
                            }

                        changes = {
                            "supplement_name": drug_name or None,
                            "dosage": dosage or None,
                            "strength": strength or None,
                            "dose_form": dose_form or None,
                            "dosage_unit": dosage_unit or None,
                            "status": status.title() if status else None,
                            "frequency": frequency or None,
                            "route": route or None,
                            "intake_type": intake_type or None,
                            "weaning_schedule": weaning_schedule or None,
                            "refills": int(refills) if refills and str(refills).isdigit() else None,
                            "quantity": quantity,
                            "comments": comments or directions or None,
                            "start_date": start_date.isoformat() if start_date else None,
                            "end_date": end_date.isoformat() if end_date else None,
                        }
                        update_data, carried = merge_update(_supplement_carry_over(current_supp), changes)
                        # The EHR sets a supplement with no status to Active,
                        # so an unreadable status would reactivate it.
                        # Named by the tool's own parameters.
                        missing = [arg for field, arg in (("supplement_name", "drug_name"), ("status", "status"))
                                   if not update_data.get(field)]
                        if missing:
                            return {
                                "error": f"Supplement {record_id} has no current value for {', '.join(missing)}, and the call didn't pass one; nothing was changed.",
                                "guidance": f"Pass {', '.join(missing)} explicitly.",
                            }
                        log_merge(logger, "managePatientDrugs", record_id, changes, carried)

                        response = await client.put(f"/patients/{patient_id}/supplements/{record_id}", data=update_data)

                        if response.get("supplements"):
                            for s in response["supplements"]:
                                if isinstance(s, dict) and "supplement_name" in s:
                                    s.setdefault("drug_name", s["supplement_name"])
                            response["guidance"] = f"Supplement {record_id} updated successfully. Changes are reflected in the patient's supplement list."
                    
                    return strip_empty_values(response)
                    
                case "discontinue":
                    if not record_id:
                        return {
                            "error": "record_id required to discontinue drug",
                            "guidance": "Use action='list' to find the medication/supplement record_id first."
                        }

                    if substance_type == "medication":
                        # GET current record to preserve required fields the API mandates on
                        # every PUT. Walks every page, not just the first — action="list" can
                        # point a caller at a record on page 2+ (CH-2443), and this lookup must
                        # be able to find it too.
                        current_med, lookup_error = await _find_medication_by_id(
                            client, patient_id, record_id,
                            verify_guidance="This fetches by patient_id, so a 4xx usually means a bad patient_id, not a bad medication record_id. Verify the patient_id with findPatients(), then action='list' to recheck the medication.",
                        )
                        if lookup_error:
                            return lookup_error
                        if not current_med:
                            return {
                                "error": f"Medication record {record_id} not found",
                                "guidance": "Use action='list' to verify the record_id exists for this patient."
                            }

                        _dispense = current_med.get("dispense")
                        discontinue_data: Dict[str, Any] = {
                            "is_active": False,
                            "directions": current_med.get("directions", ""),
                            "dispense": float(_dispense) if _dispense not in (None, "") else 30.0,
                            "refills": str(current_med.get("refills", "0")),
                            "substitute_generic": current_med.get("substitute_generic", False),
                            "manufacturing_type": current_med.get("manufacturing_type", "Manufactured"),
                        }
                        _enc_id = current_med.get("encounter_id")
                        if _enc_id:
                            discontinue_data["encounter_id"] = int(_enc_id)
                        response = await client.put(f"/patients/{patient_id}/medications/{record_id}", data=discontinue_data)

                        if response.get("medications"):
                            response["guidance"] = f"Medication {record_id} discontinued. Patient should stop taking this medication. Document discontinuation reason in next encounter with manageEncounter()."
                    else:
                        # Discontinue goes through the same full-record update,
                        # so it reads the supplement and changes only the status
                        # (CH-2274) — walking every page, same as the update
                        # branch above (CH-2444).
                        current_supp, err = await _read_supplement(client, patient_id, record_id)
                        if err:
                            return err
                        if current_supp is None:
                            return {
                                "error": f"Supplement record {record_id} not found; nothing was changed.",
                                "guidance": "Use action='list' to verify the record_id exists for this patient."
                            }
                        changes = {"status": "Inactive"}
                        update_data, carried = merge_update(_supplement_carry_over(current_supp), changes)
                        if not update_data.get("supplement_name"):
                            return {
                                "error": f"Supplement {record_id} has no current name; nothing was changed.",
                                "guidance": "Use action='list' to check the record.",
                            }
                        log_merge(logger, "managePatientDrugs", record_id, changes, carried)

                        response = await client.put(f"/patients/{patient_id}/supplements/{record_id}", data=update_data)

                        if response.get("supplements"):
                            for s in response["supplements"]:
                                if isinstance(s, dict) and "supplement_name" in s:
                                    s.setdefault("drug_name", s["supplement_name"])
                            response["guidance"] = f"Supplement {record_id} discontinued. This supplement is no longer part of the patient's active regimen."
                    
                    return strip_empty_values(response)
                
        except Exception as e:
            logger.error(f"Error in managePatientDrugs: {e}")
            return {
                "error": str(e), 
                "guidance": f"Drug {action} failed for {substance_type}. For safety, always check allergies with managePatientAllergies() before prescribing medications."
            }

@clinical_data_mcp.tool(app=True)
@with_tool_metrics()
async def managePatientAllergies(
    action: Literal["add", "list", "update", "delete"],
    patient_id: str,
    record_id: Optional[str] = None,
    patient_allergy_id: Optional[str] = None,  # alias: this tool's own "list" output names the id this way, not record_id (CH-1954 tracker #5)

    # Allergy fields
    allergen: Optional[str] = None,
    allergy_type: Optional[str] = None,
    severity: Optional[str] = None,
    reactions: Optional[str] = None,
    allergy_status: Optional[str] = None,
    allergy_date: Optional[date] = None,
    comments: Optional[str] = None,

    # List filters
    severity_filter: Optional[str] = None,
    type_filter: Optional[str] = None,
    limit: Optional[int] = None,
    page: Optional[int] = None,
    per_page: Optional[int] = None,

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient allergies.

    <usecase>
    Critical allergy management with safety alerts - document patient allergies, update allergy information,
    and maintain allergy safety checks. Essential for safe prescribing and clinical decision-making.
    </usecase>
    
    <instructions>
    Actions:
    - "add": Document new allergy (requires allergen, allergy_type, severity, reactions, allergy_date)
    - "list": Show all patient allergies (optionally filter by severity/type)
    - "update": Modify existing allergy (requires record_id + whichever fields are changing — any field you omit keeps its current value, fetched automatically)
    - "delete": Remove allergy record (requires record_id)
    
    Safety critical: Always check allergies before prescribing medications.
    Common allergens: "Penicillin", "Latex", "Shellfish", "Nuts", "Contrast dye"
    Severity levels: "Mild", "Moderate", "Severe"
    Allergy types: "Medication", "Drug Substance", "Environmental", "Food", "Plant", "Animal", "Latex"
    Status values: "Active", "Inactive"

    List filters:
    - severity_filter: e.g., severity_filter="Severe"
    - type_filter: e.g., type_filter="Drug"
    - limit: e.g., limit=50
    - page / per_page: the EHR paginates allergies server-side at 50 rows per page by default. An allergy list result carries list_truncated — when it is true the patient has MORE allergies than the ones returned, and the counts in the guidance describe the returned page, NOT the patient's total. Pass page=2, page=3, ... to read the rest before drawing any conclusion about the patient's complete allergy list. per_page raises the page size.

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        comments: NOT supported on "add" (confirmed against the API's own request schema, which has no comments key and rejects undeclared ones); silently dropped with a WARNING in guidance if provided. Use reactions or managePatientNotes() instead.
        record_id: Identifies one specific allergy record, for "update"/"delete" only — the value of that row's own "record_id" field from this tool's "list" output. Never reuse an encounter_id or another tool's record_id here.
        patient_allergy_id: Same purpose as record_id — this tool's own "list" output actually names each row's id "patient_allergy_id", not "record_id"; pass whichever one you read off the row, they're equivalent.
    """
    auth = resolve_auth("managePatientAllergies")
    record_id = record_id or patient_allergy_id

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "list":
                    # /patients/{id}/allergies paginates server-side via the generic
                    # ReportSelectQuery engine (APIRequestByGet.xml's <PageContext>
                    # block), defaulting to 50 rows/page, and writes
                    # page_context.has_more_page on every response. This is the SAME
                    # generic engine supplements/quicknotes/recalls use — NOT the
                    # hand-written Range managePatientDrugs's medication branch uses.
                    list_params: Dict[str, Any] = {}
                    if page is not None:
                        list_params["page"] = page
                    if per_page is not None:
                        list_params["per_page"] = per_page
                    response = await client.get(f"/patients/{patient_id}/allergies", params=list_params)
                    if (reason := read_failure(response)) is not None:
                        return failed_read_result("this patient's allergies", reason)
                    allergies = response.get("allergies") or []
                    # The size of THIS PAGE, not the patient's allergy total — kept
                    # under its existing name for wire compatibility; list_truncated
                    # below is what a caller should branch on.
                    total_count = len(allergies)

                    wrappers = []
                    for a in allergies:
                        wrappers.append({
                            **(a or {}),
                            "_orig": a,
                            "allergy_type": (a or {}).get("allergy_type") or (a or {}).get("type"),
                        })

                    filters: Dict[str, Any] = {}
                    if severity_filter:
                        filters["severity"] = severity_filter
                    if type_filter:
                        filters["allergy_type"] = type_filter

                    filtered = filter_items(wrappers, filters=filters or None, limit=limit)
                    response["allergies"] = [w.get("_orig", w) for w in filtered["items"]]
                    response["total_count"] = total_count
                    response["filtered_count"] = filtered["filtered_count"]

                    allergy_count = len(response["allergies"])
                    severe_allergies = [a for a in response["allergies"] if str(a.get("severity", "")).lower() in ["severe", "life-threatening"]]

                    # Computed unconditionally — not just when allergy_count > 0 — so
                    # list_truncated is always present, even on an empty page
                    # (CH-2444 review: it was previously absent there entirely).
                    truncated = set_list_truncated(
                        response,
                        response,
                        returned=allergy_count,
                        fetched=filtered["filtered_count"],
                    )
                    _api_has_more = page_has_more(response)
                    _limit_dropped = filtered["filtered_count"] > allergy_count

                    if allergy_count > 0:
                        guidance = f"Showing {allergy_count} {'allergy' if allergy_count == 1 else 'allergies'} on this page"
                        if severe_allergies:
                            guidance += f", including {len(severe_allergies)} severe/life-threatening allergies"
                        if truncated:
                            guidance = build_truncation_warning(
                                guidance, "allergies", api_has_more=_api_has_more,
                                limit_dropped=_limit_dropped, page=page,
                            )
                            guidance += " Do not rule out an allergy from this page alone."
                        # rstrip, not a bare append — the truncated branch above already
                        # ends in "." (Vibhu's review: this was producing ".." when
                        # truncated: "...alone.. CRITICAL: ...").
                        guidance = guidance.rstrip(".") + ". CRITICAL: Review all allergies before prescribing with manageMedications() or managePatientDrugs()."
                    else:
                        # An empty result here does NOT always mean "patient has no
                        # allergies" — page > 1 past the last page, or severity_filter/
                        # type_filter removing every row, both land here too. Saying
                        # "no allergies documented" for either is a false negative on
                        # a safety-critical check (CH-2444 review).
                        guidance = build_empty_page_guidance(
                            "allergies", total_count=total_count, filtered_count=filtered["filtered_count"],
                            page=page, api_has_more=_api_has_more, limit=limit,
                            none_documented_msg=(
                                "No allergies documented. Before prescribing medications, confirm with"
                                " patient if they have any known allergies."
                            ),
                        )
                    response["guidance"] = guidance
                    return app_result(strip_empty_values(response), "allergy_list")
                    
                case "add":
                    required = [allergen, allergy_type, severity, reactions, allergy_date]
                    if not all(required):
                        return {
                            "error": "Missing required fields for allergy",
                            "guidance": "For allergies, provide: allergen, allergy_type, severity, reactions, and allergy_date. This is critical safety information."
                        }
                    
                    allergy_data = {
                        "allergen": allergen,
                        "type": allergy_type,
                        "severity": severity,
                        "reactions": reactions,
                        "date": allergy_date.isoformat(),
                        "status": allergy_status or "Active"
                    }

                    # CONFIRMED against the backend's own request schema
                    # (addPatientAllergiesJSON in security-api-patients.xml): it
                    # declares exactly type/allergen/severity/date/status/reactions
                    # and has no <extrakey> escape hatch, so this jsontemplate
                    # rejects ANY undeclared key with HTTP 400 "Extra key found in
                    # JSON" — the whole call fails, not just the extra field.
                    # "comments" was never one of the declared keys; same bug class
                    # already found and fixed for managePatientDrugs' medications
                    # path below (see the comment there, 2026-08-27) — dropped here
                    # too rather than sending a field the backend has never accepted.
                    comments_dropped = bool(comments)

                    response = await client.post(f"/patients/{patient_id}/allergies", data=allergy_data)
                    if response.get("patient_allergy"):
                        severity_warning = ""
                        if severity.lower() in ["severe"]:
                            severity_warning = "SEVERE ALLERGY ALERT: This will trigger warnings during prescribing."
                        guidance = f"Allergy to '{allergen}' documented successfully.{severity_warning} All providers will see this allergy alert when prescribing medications."
                        if comments_dropped:
                            guidance += (
                                " WARNING: comments was provided but NOT sent — this field "
                                "isn't supported on allergy add (the API's request schema has no "
                                "such key and rejects undeclared ones). Document this detail "
                                "elsewhere, e.g. reactions or a clinical note via managePatientNotes()."
                            )
                        response["guidance"] = guidance
                    return strip_empty_values(response)
                    
                case "update":
                    if not record_id:
                        return {
                            "error": "record_id required for updates",
                            "guidance": "Use action='list' to find the allergy record_id first."
                        }

                    # GET current record and merge-fill whatever the caller didn't
                    # explicitly supply — mirrors managePatientDrugs' update branch
                    # (clinical_data.py ~line 726), which already solves this; the
                    # old flat required-field check pushed the full burden of
                    # resupplying every unchanged field onto the caller (CH-1954
                    # tracker #6).
                    current_resp = await client.get(f"/patients/{patient_id}/allergies")
                    current_allergies = current_resp.get("allergies", [])
                    current_allergy = next(
                        (a for a in current_allergies if str(a.get("patient_allergy_id") or a.get("record_id")) == str(record_id)),
                        None,
                    )
                    if not current_allergy:
                        return {
                            "error": f"Allergy record {record_id} not found",
                            "guidance": "Use action='list' to verify the record_id exists for this patient."
                        }

                    # Raw list-output shape (confirmed via tests/test_app_views.py):
                    # "type" not "allergy_type", "observed_on" not "date", and
                    # "reactions" is a list of strings there but a single
                    # string on the write side. "status"/"display_status" need
                    # more than a key rename: they're a raw boolean-shaped flag
                    # ("1"/"0", "true"/"false" — confirmed live, CH-1954 tracker
                    # #9), not the write side's "Active"/"Inactive" enum word.
                    # decode_boolean_status (common/field_validation.py) is the
                    # same translation common/app_views.py's _decode_status uses
                    # for display (allergy_list_view checks "display_status"
                    # then "status", same precedence used here) — shared rather
                    # than re-copied so the decode only needs fixing once.
                    _current_reactions = current_allergy.get("reactions")
                    if isinstance(_current_reactions, list):
                        _current_reactions = ", ".join(str(r) for r in _current_reactions)

                    _display_status = current_allergy.get("display_status")
                    _current_status = decode_boolean_status(
                        _display_status if _display_status not in (None, "") else current_allergy.get("status")
                    )

                    update_data = {
                        "allergen": allergen or current_allergy.get("allergen", ""),
                        "type": allergy_type or current_allergy.get("type") or current_allergy.get("allergy_type", ""),
                        "severity": severity or current_allergy.get("severity", ""),
                        "status": allergy_status or _current_status,
                        "reactions": reactions if reactions is not None else (_current_reactions or ""),
                        "date": allergy_date.isoformat() if allergy_date else (current_allergy.get("observed_on") or current_allergy.get("date", "")),
                    }

                    response = await client.put(f"/patients/{patient_id}/allergies/{record_id}", data=update_data)
                    if response.get("patient_allergy"):
                        response["guidance"] = f"Allergy record {record_id} updated successfully. Updated allergy information is now active in safety alerts."
                    return strip_empty_values(response)
                    
                case "delete":
                    if not record_id:
                        return {
                            "error": "record_id required for deletion",
                            "guidance": "Use action='list' to find the allergy record_id first."
                        }
                    
                    response = await client.delete(f"/patients/{patient_id}/allergies/{record_id}")
                    if response.get("code") == "0":
                        response["guidance"] = f"Allergy record {record_id} deleted successfully. This allergy will no longer appear in clinical alerts. Ensure this is correct before prescribing."
                    return strip_empty_values(response)
                    
        except Exception as e:
            logger.error(f"Error in managePatientAllergies: {e}")
            return {
                "error": str(e),
                "guidance": f"Allergy {action} failed. This is critical safety information - ensure allergies are properly documented before any prescribing."
            }

_DIAGNOSIS_ID_KEYS = ("patient_diagnosis_id", "diagnosis_map_id", "record_id", "id")


def _find_diagnosis(response: Any, record_id: str) -> Optional[Dict[str, Any]]:
    """Pick the diagnosis out of `GET /patients/{id}/diagnoses/{record_id}`.

    The read is for one record, but it answers with a list, like the add and
    update responses. Match on the record id when the item carries one; accept a
    lone item that carries no id key at all.
    """
    if not isinstance(response, dict):
        return None
    items = response.get("patient_diagnoses") or response.get("diagnoses") or []
    items = [d for d in items if isinstance(d, dict)]
    for d in items:
        if any(str(d.get(k)) == str(record_id) for k in _DIAGNOSIS_ID_KEYS if d.get(k) is not None):
            return d
    if len(items) == 1 and not any(items[0].get(k) is not None for k in _DIAGNOSIS_ID_KEYS):
        return items[0]
    return None


def _diagnosis_carry_over(dx: Dict[str, Any]) -> Dict[str, Any]:
    """The fields a diagnosis update must send again so they aren't erased.

    `PatientsBeanImpl.updateDiagnosis` sets COMMENTS and STATUS on every
    update, so both are carried over. It only sets FROM_DATE and TO_DATE when
    they're sent, so those are left out: the EHR keeps them, and sending back
    the read's copy could change their format.
    """
    return {
        "status": dx.get("status") or dx.get("diagnosis_status"),
        "comments": dx.get("comments"),
    }


@clinical_data_mcp.tool(app=True)
@with_tool_metrics()
async def managePatientDiagnoses(
    action: Literal["add", "list", "update", "delete"],
    patient_id: str,
    record_id: Optional[str] = None,
    patient_diagnosis_id: Optional[str] = None,  # alias: this tool's own "list" output names the id this way, not record_id (CH-1954 tracker #5)

    # Diagnosis fields
    diagnosis_name: Optional[str] = None,
    diagnosis_code: Optional[str] = None,
    code_type: Optional[Literal["ICD10", "SNOMED"]] = None,
    diagnosis_status: Optional[Literal["Active", "Inactive", "Resolved"]] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    encounter_id: Optional[str] = None,
    diagnosis_order: Optional[int] = None,
    comments: Optional[str] = None,

    # List filters (optional)
    status_filter: Optional[str] = None,
    code_type_filter: Optional[str] = None,
    limit: Optional[int] = None,
    
    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient diagnoses.
    
    <usecase>
    Complete diagnosis management for patient problem lists - add new diagnoses, update existing conditions,
    and maintain accurate medical problem lists. Essential for clinical reasoning and care planning.
    </usecase>
    
    <instructions>
    Actions:
    - "add": Add new diagnosis (requires diagnosis_name, diagnosis_code, code_type)
    - "list": Show all patient diagnoses (optionally filter by status, code type, and/or date range)
    - "update": Modify existing diagnosis (requires record_id + only the fields to change: diagnosis_status, comments, from_date, to_date). Fields you don't pass keep their current values. A field can't be cleared through this tool.
    - "delete": Remove diagnosis (requires record_id). Ask the user if they are sure they want to delete the diagnosis before proceeding.
    
    Code types: "ICD10", "SNOMED"
    Status options: "Active", "Inactive", "Resolved"
    List filters:
    - status_filter: filter by diagnosis_status (e.g., status_filter="Active")
    - code_type_filter: filter by code_type (e.g., code_type_filter="ICD10")
    - from_date / to_date: best-effort date filtering (e.g., from_date="2025-01-01", to_date="2025-12-31")
    - limit: e.g., limit=25
    Use encounter_id to link diagnosis to specific visit for billing and documentation

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        diagnosis_code: When code_type="ICD10": one letter, two digits, optionally followed by "." and 1-4 alphanumeric characters, uppercase (e.g. "L23.9", "S72.001A", or "L239"). SNOMED codes are numeric and not format-checked here.
        record_id: Identifies one specific diagnosis record, for "update"/"delete" only — the value of that row's own "record_id" field from this tool's "list" output. Never reuse an encounter_id or another tool's record_id here (this is the exact mix-up that previously deleted the wrong record).
        patient_diagnosis_id: Same purpose as record_id — this tool's own "list" output actually names each row's id "patient_diagnosis_id", not "record_id"; pass whichever one you read off the row, they're equivalent.
        encounter_id: Identifies the encounter a diagnosis is tied to — from manageEncounter()'s own output. Not interchangeable with record_id.
    """
    auth = resolve_auth("managePatientDiagnoses")
    record_id = record_id or patient_diagnosis_id

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "list":
                    params = {}
                    if encounter_id:
                        params["encounter_id"] = int(encounter_id)
                    
                    endpoint = f"/patients/{patient_id}/diagnoses"
                    if params:
                        endpoint += "?" + "&".join([f"{k}={v}" for k, v in params.items()])

                    # CH-2315: deliberately not paginated. DiagnosisAPIHandler.java:164 sets
                    # sq.setRange(new Range(0, -1)) — this codebase's explicit "no limit"
                    # idiom, confirmed by reading the EHR backend source directly, not
                    # inferred from a sandbox response (a page that merely isn't full looks
                    # identical to a genuinely unpaginated endpoint). The EHR returns every
                    # diagnosis for the patient; no list_truncated here is correct, not a
                    # gap. Don't "fix" this into paginating without re-confirming against the
                    # backend first.
                    response = await client.get(endpoint)
                    diagnoses = response.get("diagnoses") or response.get("patient_diagnoses") or []
                    total_count = len(diagnoses)

                    wrappers = []
                    for d in diagnoses:
                        status_val = (d or {}).get("diagnosis_status") or (d or {}).get("status")
                        code_val = (d or {}).get("code_type") or (d or {}).get("codeType")
                        dx_date = (d or {}).get("from_date") or (d or {}).get("date") or (d or {}).get("created_date") or (d or {}).get("to_date")
                        wrappers.append({
                            **(d or {}),
                            "_orig": d,
                            "diagnosis_status": status_val,
                            "code_type": code_val,
                            "diagnosis_date": dx_date,
                        })

                    filters: Dict[str, Any] = {}
                    if status_filter:
                        filters["diagnosis_status"] = status_filter
                    if code_type_filter:
                        filters["code_type"] = code_type_filter

                    filtered_wrappers = wrappers
                    if filters:
                        filtered_wrappers = filter_items(filtered_wrappers, filters=filters)["items"]
                    if from_date:
                        filtered_wrappers = filter_items(filtered_wrappers, filters={"diagnosis_date": {"op": "gte", "value": from_date}})["items"]
                    if to_date:
                        filtered_wrappers = filter_items(filtered_wrappers, filters={"diagnosis_date": {"op": "lte", "value": to_date}})["items"]

                    filtered_count = len(filtered_wrappers)
                    limited_wrappers = filter_items(filtered_wrappers, filters=None, limit=limit)["items"] if limit is not None else filtered_wrappers

                    response["diagnoses"] = [w.get("_orig", w) for w in limited_wrappers]
                    response["total_count"] = total_count
                    response["filtered_count"] = filtered_count

                    if response.get("diagnoses"):
                        active_dx = [d for d in response["diagnoses"] if str(d.get("status") or d.get("diagnosis_status") or "").lower() == "active"]
                        guidance = f"Patient has {total_count} documented diagnoses; {filtered_count} match the provided filters ({len(active_dx)} active in returned list)"
                        if encounter_id:
                            guidance += f" (API filtered by encounter {encounter_id})"
                        guidance += ". Use manageMedications() or managePatientDrugs() to prescribe treatments for active diagnoses."
                        response["guidance"] = guidance
                    else:
                        response["guidance"] = "No diagnoses found matching the provided filters. Use action='add' to document patient conditions for proper care planning."

                    return app_result(strip_empty_values(response), "diagnosis_list")
                    
                case "add":
                    required = [diagnosis_name, diagnosis_code, code_type]
                    if not all(required):
                        return {
                            "error": "Missing required fields for diagnosis",
                            "guidance": "For diagnoses, provide: diagnosis_name, diagnosis_code, and code_type (e.g., 'ICD10'). This ensures proper medical coding and billing."
                        }

                    # SNOMED codes are numeric and not format-checked here — only
                    # ICD-10 has a confirmed regex at the backing REST layer.
                    if code_type == "ICD10":
                        diagnosis_code, code_err = check_icd10(diagnosis_code)
                        if code_err:
                            return {
                                "error": "Invalid diagnosis_code format",
                                "field_errors": {"diagnosis_code": code_err},
                                "guidance": "Provide a valid ICD-10 code (e.g., 'L23.9') or use code_type='SNOMED' for a SNOMED code."
                            }

                    diagnosis_data = [{
                        "name": diagnosis_name,
                        "code": diagnosis_code,
                        "code_type": code_type,
                        "status": diagnosis_status or "Active"
                    }]
                    if diagnosis_order:
                        diagnosis_data[0]["diagnosis_order"] = diagnosis_order
                    if encounter_id:
                        diagnosis_data[0]["encounter_id"] = int(encounter_id)
                    if comments:
                        diagnosis_data[0]["comments"] = comments
                    if from_date:
                        diagnosis_data[0]["from_date"] = from_date
                    if to_date:
                        diagnosis_data[0]["to_date"] = to_date
                    if diagnosis_order:
                        diagnosis_data[0]["diagnosis_order"] = str(diagnosis_order)
                    response = await client.post(f"/patients/{patient_id}/diagnoses", data=diagnosis_data)
                    if response.get("patient_diagnoses"):
                        guidance = f"Diagnosis '{diagnosis_name}' ({diagnosis_code}) added successfully to problem list."
                        if encounter_id:
                            guidance += f" Linked to encounter {encounter_id} for billing."
                        guidance += " Consider appropriate treatments (medications, supplements, etc.) with managePatientDrugs() or schedule follow-up with manageAppointments()."
                        response["guidance"] = guidance
                    return strip_empty_values(response)
                    
                case "update":
                    if not record_id:
                        return {
                            "error": "record_id required for updates",
                            "guidance": "Use action='list' to find the diagnosis record_id first."
                        }
                    
                    # The EHR writes status and comments on every update, sent or
                    # not, so an update that leaves one out erases it (CH-2274).
                    # Read the diagnosis and carry those two over.
                    current_resp = await client.get(f"/patients/{patient_id}/diagnoses/{record_id}")
                    if isinstance(current_resp, dict) and current_resp.get("error"):
                        return {
                            "error": f"Could not read diagnosis {record_id} before updating it; nothing was changed.",
                            "guidance": "Use action='list' to verify the record_id exists for this patient.",
                        }
                    current_dx = _find_diagnosis(current_resp, record_id)
                    if current_dx is None:
                        return {
                            "error": f"Diagnosis record {record_id} not found; nothing was changed.",
                            "guidance": "Use action='list' to verify the record_id exists for this patient.",
                        }

                    changes = {
                        "status": diagnosis_status or None,
                        "comments": comments or None,
                        "from_date": from_date or None,
                        "to_date": to_date or None,
                    }
                    update_data, carried = merge_update(_diagnosis_carry_over(current_dx), changes)
                    if not update_data.get("status"):
                        return {
                            "error": f"Diagnosis {record_id} has no current value for status, and the call didn't pass one; nothing was changed.",
                            "guidance": "Pass diagnosis_status explicitly.",
                        }
                    log_merge(logger, "managePatientDiagnoses", record_id, changes, carried)

                    response = await client.put(f"/patients/{patient_id}/diagnoses/{record_id}", data=update_data)
                    if response.get("patient_diagnoses"):
                        status_msg = f" Status updated to '{diagnosis_status}'." if diagnosis_status else ""
                        response["guidance"] = f"Diagnosis {record_id} updated successfully.{status_msg} Changes are reflected in the patient's active problem list."
                    return strip_empty_values(response)
                    
                case "delete":
                    if not record_id:
                        return {
                            "error": "record_id required for deletion",
                            "guidance": "Use action='list' to find the diagnosis record_id first."
                        }
                    
                    response = await client.delete(f"/patients/{patient_id}/diagnoses/{record_id}")
                    if response.get("code") == "0":
                        response["guidance"] = f"Diagnosis {record_id} removed from problem list. Ensure this doesn't affect ongoing treatment plans."
                    return strip_empty_values(response)
                    
        except Exception as e:
            logger.error(f"Error in managePatientDiagnoses: {e}")
            return {
                "error": str(e),
                "guidance": f"Diagnosis {action} failed. Accurate diagnosis documentation is essential for proper patient care and billing."
            }
