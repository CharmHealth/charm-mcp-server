from fastmcp import FastMCP, Context
from common.auth import resolve_auth
from common.app_views import app_result
from typing import Optional, List, Dict, Any, Literal, TypedDict
from datetime import date
from api import CharmHealthAPIClient
from common.utils import (
    build_params_from_locals,
    failed_read_result,
    page_has_more,
    read_failure,
    set_list_truncated,
    strip_empty_values,
)
import logging
from telemetry import telemetry, with_tool_metrics

logger = logging.getLogger(__name__)

core_tools_mcp = FastMCP(name="CharmHealth Core Tools MCP Server")

# RBAC privilege tokens confirmed against the real /members?privilege= filter.
# "sign_encounter" is the pre-existing hardcoded filter used by "providers"/"overview".
# "add_medications" is CH-770's scope-of-practice gate token (see cortex's policy.py).
# The backend's behavior for an unrecognized token isn't documented/confirmed — until
# a new token is verified with the backend team, keep this list exhaustive rather than
# accepting anything the caller passes.
_CONFIRMED_PRIVILEGE_TOKENS = {"sign_encounter", "add_medications"}

# The App view for each info_type, chosen from the case that ran. The payload's
# keys cannot decide it: providers_by_privilege also returns "providers", and
# overview returns facilities and providers together. Only info_types whose
# widget exists in cortex and NoEHR get a view; the rest return plain JSON,
# which still carries every id the model needs.
_PRACTICE_INFO_VIEWS = {"facilities": "facility_list", "providers": "provider_list"}

@core_tools_mcp.tool(app=True)
@with_tool_metrics()
async def findPatients(
    query: Optional[str] = None,
    search_type: Literal["name", "phone", "email", "record_id", "demographics", "advanced"] = "name",
    facility_id: Optional[str] = "ALL",
    limit: Optional[int] = 10,
    
    # Advanced search fields
    category_id: Optional[int] = None,
    gender: Optional[str] = None,
    age_min: Optional[int] = None,
    age_max: Optional[int] = None,
    blood_group: Optional[str] = None,
    language: Optional[str] = None,
    marital_status: Optional[str] = None,
    
    # Location-based search
    state: Optional[str] = None,
    city: Optional[str] = None,
    country: Optional[str] = None,
    postal_code: Optional[str] = None,
    
    # Time-based search  
    created_after: Optional[date] = None,
    created_before: Optional[date] = None,
    modified_after: Optional[date] = None,
    modified_before: Optional[date] = None,
    
    # Status and activity
    status: Optional[Literal["active", "inactive", "all"]] = "active",
    has_phr_account: Optional[bool] = None,
    
    # Sorting and pagination
    sort_by: Optional[Literal["name", "created_date", "modified_date"]] = "name",
    sort_order: Optional[Literal["asc", "desc"]] = "asc",
    page: Optional[int] = 1,

    response_format: Optional[Literal["concise", "detailed"]] = None,  # reserved for cortex; no behavior change yet (J13/CH-695)

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Find patients.

    <usecase>
    Find patients quickly using natural search terms or specific criteria. Handles everything from 
    "find John Smith" to complex searches like "elderly diabetes patients in California". 
    Essential first step for any patient-related task.
    </usecase>
    
    <instructions>
    Quick searches: Use search_type="name" with query="John Smith" for basic name searches
    Phone lookups: Use search_type="phone" with query="555-1234" (handles any format)
    Medical record: Use search_type="record_id" with query="MR123456"
    
    Complex searches: Use search_type="advanced" with multiple criteria:
    - Age ranges: age_min=65, age_max=80 for elderly patients
    - Location: state="CA", city="Los Angeles" for geographic filtering  
    - Medical: blood_group="O+", language="Spanish" for clinical needs
    
    Always returns patient_id needed for other tools. Start here before any patient operations.

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>
    """
    auth = resolve_auth("findPatients")
    
    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            # Build parameters based on search type and criteria
            params = {
                "facility_id": facility_id, 
                "per_page": limit,
                "page": page
            }
            
            # Handle sorting
            if sort_by == "name":
                params["sort_column"] = "full_name"
            elif sort_by == "created_date":
                params["sort_column"] = "created_date"
            elif sort_by == "modified_date":
                params["sort_column"] = "modified_date"
            
            if sort_order == "asc":
                params["sort_order"] = "A"
            else:
                params["sort_order"] = "D"
            
            # Handle status filtering
            if status == "active":
                params["filter_by"] = "Status.Active"
            elif status == "inactive":
                params["filter_by"] = "Status.Locked"
            # "all" means no filter_by parameter
            
            match search_type:
                case "name":
                    if query:
                        parts = query.strip().split()
                        if len(parts) >= 2:
                            # Multi-word: search first + last name fields directly
                            # Avoids matching against "First (Nickname) Last" full_name format
                            params["first_name_contains"] = parts[0]
                            params["last_name_contains"] = parts[-1]
                        else:
                            # Single word: use full_name_contains to catch first names,
                            # last names, AND nicknames (e.g. "Bob" matches "Robert (Bob) Smith")
                            params["full_name_contains"] = query
                            
                case "phone":
                    if query:
                        clean_phone = query.replace("-", "").replace("(", "").replace(")", "").replace(" ", "")
                        params["mobile_contains"] = clean_phone
                        
                case "email":
                    if query:
                        params["email_contains"] = query
                        
                case "record_id":
                    if query:
                        params["record_id_contains"] = query
                        
                case "demographics":
                    # Use query for general demographic search if provided
                    if query:
                        params["full_name_contains"] = query
                        
                case "advanced":
                    # Multi-criteria search - query can be used for name if provided
                    if query:
                        params["full_name_contains"] = query
            
            # Apply advanced filters for demographics and advanced search types
            if search_type in ["demographics", "advanced"] or any([category_id, gender, age_min, age_max, blood_group, language, marital_status, state, city, country, postal_code, created_after, created_before, modified_after, modified_before, has_phr_account]):
                
                # Category and medical filters
                if category_id:
                    params["category_id"] = category_id
                if gender:
                    params["gender"] = gender
                if blood_group:
                    params["blood_group"] = blood_group
                if language:
                    params["language"] = language
                if marital_status:
                    params["marital_status"] = marital_status
                
                # Age range filtering
                if age_min:
                    params["age_greater_equals"] = age_min
                if age_max:
                    params["age_lesser_equals"] = age_max
                
                # Location filtering
                if state:
                    params["state"] = state
                if city:
                    params["city"] = city
                if country:
                    params["country"] = country
                if postal_code:
                    params["postal_code"] = postal_code
                
                # Date-based filtering
                if created_after:
                    params["created_date_start"] = created_after
                if created_before:
                    params["created_date_end"] = created_before
                
                # PHR account status
                if has_phr_account is not None:
                    params["is_phr_account_available"] = has_phr_account
            
            response = await client.get("/patients", params=params)

            # Canonical display-name field (additive, J13/CH-695): /patients
            # already returns full_name (persisted, server-computed) per
            # patient — just expose it under the name cortex's entity-cache
            # convention expects too, without touching the existing field.
            for _patient in response.get("patients") or []:
                if isinstance(_patient, dict) and "full_name" in _patient:
                    _patient.setdefault("patient_name", _patient["full_name"])

            # Enhanced response with intelligent guidance
            if response.get("patients"):
                patient_count = len(response["patients"])
                total_message = f"Found {patient_count} patient(s)"
                
                # Add search context to guidance
                search_context = []
                if search_type == "advanced" or any([age_min, age_max, blood_group, language, state, city]):
                    search_context.append("with applied filters")
                if query:
                    search_context.append(f"matching '{query}'")
                if facility_id != "ALL":
                    search_context.append(f"in facility {facility_id}")
                
                if search_context:
                    total_message += " " + " ".join(search_context)
                
                total_message += ". "
                
                # Provide contextual guidance based on results
                if patient_count == 0:
                    if search_type == "advanced":
                        message = total_message + "Try broadening your search criteria or removing some filters. Use search_type='name' for simple name searches."
                    else:
                        message = total_message + "Try a different search term, broader criteria, or search_type='advanced' for multi-criteria filtering."
                elif patient_count == 1:
                    patient = response["patients"][0]
                    patient_id = patient.get('id')
                    next_actions = []
                    
                    # Suggest immediate next actions based on common workflows
                    next_actions.append(f"reviewPatientHistory('{patient_id}') for complete clinical overview")
                    next_actions.append(f"managePatientAllergies(action='list', patient_id='{patient_id}') to check safety alerts")
                    next_actions.append(f"manageAppointments(action='list', patient_id='{patient_id}') for scheduling")
                    
                    message = total_message + f"Patient found: {patient.get('first_name', '')} {patient.get('last_name', '')}. " + \
                             f"Next steps: {' OR '.join(next_actions[:2])}."
                             
                elif patient_count >= limit:
                    message = total_message + f"Results limited to {limit}. Narrow search with more specific criteria, or use reviewPatientHistory() for each patient if reviewing multiple patients."
                else:
                    message = total_message + f"Multiple patients found. Select the correct patient_id, then use reviewPatientHistory() for clinical overview or managePatientAllergies() to check safety information."
                
                # Add filter suggestions based on current search
                suggestions = []
                if search_type != "advanced" and patient_count > 10:
                    suggestions.append("Consider using search_type='advanced' with demographic filters to narrow results")
                if not any([age_min, age_max]) and search_type in ["demographics", "advanced"]:
                    suggestions.append("Add age_min/age_max for age-based filtering")
                if not state and search_type in ["demographics", "advanced"]:
                    suggestions.append("Add state/city for location-based filtering")
                
                if suggestions:
                    message += " Suggestions: " + "; ".join(suggestions) + "."
                
                response["guidance"] = message
                response["search_summary"] = {
                    "search_type": search_type,
                    "total_results": patient_count,
                    "page": page,
                    "filters_applied": len([f for f in [category_id, gender, age_min, age_max, blood_group, language, state, city] if f is not None])
                }
            else:
                response["guidance"] = "No patients found. Check your search criteria and try again. Use search_type='name' for basic name searches or search_type='advanced' for complex filtering."
            
            logger.info(f"findPatients completed: {search_type} search with {patient_count if response.get('patients') else 0} results")
            return app_result(strip_empty_values(response), "patient_list")
            
        except Exception as e:
            logger.error(f"Error in findPatients: {e}")
            return {
                "error": str(e),
                "guidance": "Search failed. Check your query format and parameters. For technical issues, verify API connectivity. Use simpler search criteria if advanced search fails."
            }

@core_tools_mcp.tool(app=True)
@with_tool_metrics()
async def getPracticeInfo(
    info_type: Literal["facilities", "providers", "vitals", "overview", "templates", "template_details", "procedure_codes", "providers_by_privilege", "visit_types"] = "overview",
    template_ids: Optional[str] = None,  # comma-separated, required for template_details
    code_id: Optional[str] = None,  # procedure_codes only — fetch a single code's details
    code_name: Optional[str] = None,  # procedure_codes only — filter by procedure/CPT description
    code_number: Optional[str] = None,  # procedure_codes only — filter by CPT/HCPCS number, e.g. "99214"
    privilege: Optional[str] = None,  # RBAC privilege token, required for providers_by_privilege
    ctx: Context = None
) -> Dict[str, Any]:
    """
    Get practice information.
    
    <usecase>
    Get essential practice information needed for other operations - available facilities,
    providers, vital signs templates, etc. Use this to understand practice setup and get IDs for other tools.
    </usecase>
    
    <instructions>
    - "facilities": List all practice locations with IDs needed for scheduling
    - "providers": List all providers with IDs needed for appointments and encounters
    - "vitals": Available vital sign templates for documentation
    - "overview": Summary of practice setup with key counts and recent activity
    - "templates": List all available SOAP templates (id, name, type) for the practice
    - "template_details": Full template schema (widgets + entries) for given template_ids (comma-separated)
    - "procedure_codes": The practice's procedure/CPT code catalog — code_id, code_number
      (e.g. "99214"), code_name, charge, modifiers. Lab codes are excluded. Returns the full
      catalog by default; pass code_id, code_name, or code_number to look up/filter to a
      specific procedure instead of fetching the whole fee schedule. Use code_id values from
      this list with manageEncounterProcedures(action="add") to attach a procedure to an encounter.
    - "providers_by_privilege": List providers holding a specific RBAC privilege token. Only confirmed tokens are
      accepted (currently "sign_encounter", "add_medications" — the latter per CH-770's scope-of-practice gate,
      see cortex's policy.py privilege map; other tokens are rejected until confirmed against the backend, since
      an unrecognized token's server-side behavior is not yet verified). Requires `privilege`. Use to check
      scope-of-practice/role authorization before allowing a role-gated action, by checking whether a given
      member_id appears in the returned list. The response is trimmed to identity fields (member_id, full_name,
      provider_name) since this mode only needs to answer a membership question. If `list_truncated` is true,
      the list is paginated and incomplete — do not treat a missing member_id as "unauthorized" in that case.
    - "visit_types": The practice's visit types (visit_type_id, visit_type, duration, appointment_mode) with
      the SOAP templates configured against each one in `chart_templates`. Use a visit type's chart_templates
      to decide which template_ids to attach with manageEncounter(action="update"), instead of guessing from
      the full practice-wide list in info_type="templates". `chart_templates` is an empty list when the
      practice has configured no template for that visit type.

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>
    """
    auth = resolve_auth("getPracticeInfo")
    
    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            result = {"practice_info_type": info_type}

            def _add_provider_name(providers: list) -> list:
                # Canonical display-name field (additive, J13/CH-695):
                # /members already returns full_name (persisted,
                # server-computed) per provider — expose it under the name
                # cortex's entity-cache convention expects too, without
                # touching the existing field.
                for provider in providers:
                    if isinstance(provider, dict) and "full_name" in provider:
                        provider.setdefault("provider_name", provider["full_name"])
                return providers

            def _trim_to_identity_fields(providers: list) -> list:
                # providers_by_privilege only answers a membership question (is this
                # member_id in the set) — don't hand a security-gate consumer the full
                # staff directory (email, phone, address, NPI, licensed states) it never asked for.
                identity_fields = ("member_id", "full_name", "provider_name")
                return [
                    {k: p[k] for k in identity_fields if k in p}
                    for p in providers if isinstance(p, dict)
                ]

            # Use match for single-purpose info types, handle overview separately
            match info_type:
                case "facilities":
                    facilities_response = await client.get("/facilities")
                    if reason := read_failure(facilities_response):
                        return failed_read_result("facilities", reason)
                    result["facilities"] = facilities_response.get("facilities") or []
                    result["guidance"] = "Use facility IDs from this list when scheduling appointments or creating encounters. Each patient must be assigned to at least one facility."
                case "providers":
                    # Get providers (members with sign encounter privilege).
                    # CH-2315: this case previously sent no per_page and never read
                    # page_context at all, despite being cited in the original ticket as
                    # the "already does this right" pattern — that pattern is actually
                    # "providers_by_privilege" below, a separate case. per_page explicitly
                    # set to 200 — confirmed live (2026-12-24) that /members with no
                    # per_page already defaults to 200 (page_context.per_page: "200"),
                    # so the first cut of this fix (per_page=100) was a regression: it
                    # returned FEWER providers than main's old no-per_page behavior for
                    # any practice with 101-200 (review finding on PR #51, Vibhu).
                    providers_response = await client.get("/members", params={"privilege": "sign_encounter", "per_page": 200})
                    # A failed read must not read as zero providers / a complete,
                    # short list — same false-complete trap as the other sites this
                    # PR touches (review finding on PR #51).
                    if (reason := read_failure(providers_response)) is not None:
                        return failed_read_result("providers", reason)
                    result["providers"] = _add_provider_name(providers_response.get("members") or [])
                    result["provider_count"] = len(result["providers"])
                    truncated = set_list_truncated(result, providers_response, returned=result["provider_count"])
                    guidance = "Use provider IDs (member_id) from this list when scheduling appointments or documenting encounters. Only providers with 'sign_encounter' privilege can sign clinical documentation."
                    if truncated:
                        guidance += " WARNING: this list is truncated — more providers exist than are shown here. The practice has more than 200 members with this privilege; pagination isn't fully implemented for this info_type yet."
                    result["guidance"] = guidance
                case "vitals":
                    vitals_response = await client.get("/vitals/metrics")
                    if reason := read_failure(vitals_response):
                        return failed_read_result("vital types", reason)
                    result["available_vitals"] = vitals_response.get("vitals") or []
                    result["guidance"] = "Use these vital sign names when documenting patient vitals in encounters. Common vitals include Weight, Height, Blood Pressure, Pulse Rate, Temperature."
                case "overview":
                    # Four independent reads. One failing doesn't fail the
                    # overview, but it is flagged as <key>_unavailable with no
                    # list and no count, because an empty list and a count of 0
                    # would claim the practice has none (CH-1902).
                    overview_reads = [
                        ("facilities", "facility_count", "/facilities", None, "facilities"),
                        # per_page=200: confirmed live (2026-12-24) that /members with no
                        # per_page already defaults to 200 (review finding on PR #51, Vibhu).
                        ("providers", "provider_count", "/members", {"privilege": "sign_encounter", "per_page": 200}, "members"),
                        ("available_vitals", "vital_types_count", "/vitals/metrics", None, "vitals"),
                        ("templates", "template_count", "/templates", {"template_filter": "all_templates", "per_page": 100}, "templates"),
                    ]
                    unavailable = []
                    providers_truncated = False
                    templates_truncated = False
                    for key, count_key, endpoint, read_params, response_key in overview_reads:
                        try:
                            section_response = await client.get(endpoint, params=read_params)
                        except Exception as e:
                            section_response = {"error": str(e)}
                        if (reason := read_failure(section_response)) is not None:
                            logger.warning(f"Could not fetch {key} in overview: {reason}")
                            result[f"{key}_unavailable"] = True
                            unavailable.append(key)
                            continue
                        # read_failure counts a bare list as success, and
                        # some endpoints answer with one.
                        if isinstance(section_response, list):
                            items = section_response
                        else:
                            items = section_response.get(response_key) or []
                        if key == "providers":
                            items = _add_provider_name(items)
                            # Reflects the providers section only — overview aggregates several
                            # independent lists (facilities, vitals, templates), and only
                            # providers is known to paginate here. Named plainly in the guidance
                            # so it isn't read as covering the other sections too.
                            # A bare list (isinstance check above) has no page_context to read —
                            # set_list_truncated/page_has_more both call .get() on the response
                            # and would raise on a list (review finding on PR #51, Vibhu).
                            if not isinstance(section_response, list):
                                providers_truncated = set_list_truncated(result, section_response, returned=len(items))
                        elif key == "templates":
                            # Same per_page=100 cap as the standalone "templates" case, and it
                            # was silently uncounted here before this fix — the top-level
                            # list_truncated below reflected providers only, even though
                            # templates can be truncated independently (review finding on
                            # PR #51).
                            if not isinstance(section_response, list):
                                templates_truncated = page_has_more(section_response)
                        result[key] = items
                        result[count_key] = len(items)

                    # ORed rather than overwritten: either section being truncated makes
                    # the overview as a whole incomplete. The guidance below still names
                    # which section(s), so "truncated somewhere" doesn't read as "providers
                    # specifically" when it was actually templates, or both.
                    result["list_truncated"] = providers_truncated or templates_truncated

                    # Never claim "complete" in the same breath as a truncation WARNING
                    # (review finding on PR #51) — a reader skimming past the opening
                    # sentence could take "complete" at face value.
                    if providers_truncated or templates_truncated:
                        result["guidance"] = "Practice overview retrieved, but not complete — see the warnings below. Use specific info_type values to get detailed lists with IDs needed for patient operations. Use info_type='template_details' with template_ids to get full entry schemas for SOAP templates."
                    else:
                        result["guidance"] = "Practice overview complete. Use specific info_type values to get detailed lists with IDs needed for patient operations. Use info_type='template_details' with template_ids to get full entry schemas for SOAP templates."
                    if unavailable:
                        result["guidance"] += (
                            f" Could not be read just now: {', '.join(unavailable)}. "
                            "Don't treat those as empty; retry, or request that info_type on its own."
                        )
                    if providers_truncated:
                        result["guidance"] += " WARNING: the providers section above is truncated — more providers exist than are shown. The practice has more than 200 members with this privilege; pagination isn't fully implemented for this info_type yet."
                    if templates_truncated:
                        result["guidance"] += " WARNING: the templates section above is truncated — more templates exist than are shown. The practice has more than 100 templates; pagination isn't fully implemented for this info_type yet."

                case "templates":
                    templates_response = await client.get("/templates", params={"template_filter": "all_templates", "per_page": 100})
                    if reason := read_failure(templates_response):
                        return failed_read_result("templates", reason)
                    result["templates"] = templates_response.get("templates") or []
                    result["template_count"] = len(result["templates"])
                    # Same per_page=100 cap as every other templates fetch in this file —
                    # this standalone case never read page_context either, until Vibhu's
                    # second review on PR #51 caught it alongside the overview instance.
                    truncated = set_list_truncated(result, templates_response, returned=result["template_count"])
                    guidance = "Use template_id values from this list with info_type='template_details' to fetch full entry schemas. Filter by template_type (e.g. 'SOAP', 'Chief Complaints', 'Symptoms', 'Physical Examination', 'Assessment Notes', 'Diagnosis') to find relevant templates."
                    if truncated:
                        guidance += " WARNING: this list is truncated — more templates exist than are shown here. The practice has more than 100 templates; pagination isn't fully implemented for this info_type yet."
                    result["guidance"] = guidance

                case "template_details":
                    if not template_ids:
                        return {
                            "error": "template_ids required for template_details",
                            "guidance": "Provide comma-separated template IDs. Use info_type='templates' first to get available template IDs."
                        }
                    soap_response = await client.get("/soap/templates", params={"template_ids": template_ids})
                    if reason := read_failure(soap_response):
                        return failed_read_result("template details", reason)
                    result["soap_templates"] = soap_response.get("soap_templates") or []
                    result["guidance"] = "Each soap_template contains soap_templates_inner (widget placements) → soap_widgets → soap_widget_entries. Use entry_id values when populating entries in manageEncounter(action='update'). Entry types: 'Simple Question'/'Text Box'/'Radio' → free text; 'Yes/No Question' → 'Yes' or 'No'; 'Header' → skip (display only)."

                case "procedure_codes":
                    # GET /billing/procedures (InvoicesAPI.fetchProcedureCodes) — confirmed
                    # against webapps/ehr/WEB-INF/conf/api/rest/v1/APIRequestByGet.xml.
                    # code_id/code_name/code_number are documented filters — "same API can be
                    # used to fetch details of a procedure by sending code_id or code_name or
                    # code_number" (Billing/Procedure API/Procedure API.txt). code_type is
                    # pinned to PROCEDURE_CODE so LAB_CODE rows don't come back mixed in
                    # (PR #22 review).
                    params: Dict[str, str] = {"code_type": "PROCEDURE_CODE"}
                    if code_id:
                        params["code_id"] = code_id
                    if code_name:
                        params["code_name"] = code_name
                    if code_number:
                        params["code_number"] = code_number
                    procedures_response = await client.get("/billing/procedures", params=params)
                    if reason := read_failure(procedures_response):
                        return failed_read_result("procedure codes", reason)
                    result["procedure_codes"] = procedures_response.get("procedures") or []
                    result["procedure_code_count"] = len(result["procedure_codes"])
                    result["guidance"] = "Use code_id values from this list with manageEncounterProcedures(action='add') to attach a procedure to an encounter. code_number is the CPT/HCPCS code (e.g. '99214'); code_name is its description. Pass code_id, code_name, or code_number to look up a specific procedure instead of scanning the full catalog."


                case "providers_by_privilege":
                    if not privilege:
                        return {
                            "error": "privilege required for providers_by_privilege",
                            "guidance": f"Provide the RBAC privilege token to filter by. Confirmed tokens: {sorted(_CONFIRMED_PRIVILEGE_TOKENS)}."
                        }
                    if privilege not in _CONFIRMED_PRIVILEGE_TOKENS:
                        return {
                            "error": f"Unrecognized privilege token '{privilege}'",
                            "guidance": f"'{privilege}' has not been confirmed against the backend's /members?privilege= filter — an unrecognized token's behavior there is undocumented and may silently return every member instead of erroring. Confirmed tokens: {sorted(_CONFIRMED_PRIVILEGE_TOKENS)}. Get a new token confirmed with the backend team before adding it here."
                        }
                    # Same /members?privilege= filter the "providers"/"overview" cases already use
                    # with privilege="sign_encounter" — generalized to accept any confirmed privilege token.
                    # per_page raised from the API's default (50) since this result feeds an authorization
                    # decision: a provider on page 2 must not silently read as "lacks the privilege".
                    providers_response = await client.get("/members", params={"privilege": privilege, "per_page": 100})
                    page_context = providers_response.get("page_context") or {}
                    has_more_page = page_context.get("has_more_page", False)
                    if isinstance(has_more_page, str):
                        has_more_page = has_more_page.strip().lower() == "true"
                    result["privilege"] = privilege
                    result["providers"] = _trim_to_identity_fields(_add_provider_name(providers_response.get("members") or []))
                    result["provider_count"] = len(result["providers"])
                    result["list_truncated"] = bool(has_more_page)
                    if result["list_truncated"]:
                        result["guidance"] = f"Providers holding the '{privilege}' privilege — WARNING: this list is truncated (more pages exist). Do not treat a missing member_id as unauthorized; the practice has more than 100 members and pagination isn't fully implemented here yet."
                    else:
                        result["guidance"] = f"Providers holding the '{privilege}' privilege. Check whether a specific provider_id/member_id appears in this list to determine scope-of-practice authorization for actions gated on this privilege."

                case "visit_types":
                    # GET /settings/visittypes — the practice's visit types, each
                    # carrying the SOAP templates configured against it in
                    # "chart_templates". CONFIRMED LIVE (2026-09-21): present on
                    # ehr2.charmtracker.com, absent entirely on sandbox3, which
                    # runs an older build — a caller pointed at sandbox sees visit
                    # types with no chart_templates key at all, not an empty one.
                    #
                    # Paginated, and per_page is NOT honoured on every build (asked
                    # for 200, got page_context.per_page=50), so follow
                    # has_more_page rather than trusting one large page. Capped so a
                    # backend that never flips the flag can't spin here.
                    visit_types: list = []
                    page = 1
                    while page <= 20:
                        vt_response = await client.get(
                            "/settings/visittypes",
                            params={"page": page, "per_page": 200},
                        )
                        # The client returns {"error": ...} rather than raising, and
                        # `.get("visittypes") or []` on that reads as "no visit
                        # types" — which then reported a confident "0 of 0
                        # configured" to a caller that may skip template checks on
                        # the strength of it. A failure on any page fails the call:
                        # a partial list presented as complete is the same mistake.
                        if not isinstance(vt_response, dict) or vt_response.get("error"):
                            return {
                                "error": f"Could not read visit types: {str(vt_response.get('error') if isinstance(vt_response, dict) else vt_response)[:200]}",
                                "guidance": "The visit-types read failed, so it isn't known which templates are configured. Retry; don't treat this as the practice having none.",
                            }
                        visit_types.extend(vt_response.get("visittypes") or [])
                        page_context = vt_response.get("page_context") or {}
                        if str(page_context.get("has_more_page", "")).lower() != "true":
                            break
                        page += 1

                    result["visit_types"] = visit_types
                    result["visit_type_count"] = len(visit_types)
                    linked = sum(1 for v in visit_types if isinstance(v, dict) and v.get("chart_templates"))
                    result["guidance"] = (
                        f"{linked} of {len(visit_types)} visit type(s) have chart_templates configured. "
                        "Each chart_templates entry is a SOAP template linked to that visit type in practice "
                        "settings — pass its template_id to manageEncounter(action='update', template_ids=...) "
                        "to attach it to an encounter. An empty chart_templates means the practice linked no "
                        "template to that visit type, so fall back to info_type='templates' and pick from the "
                        "practice-wide list."
                    )

            logger.info(f"getPracticeInfo completed for {info_type}")
            payload = strip_empty_values(result)
            widget_type = _PRACTICE_INFO_VIEWS.get(info_type)
            return app_result(payload, widget_type) if widget_type else payload
            
        except Exception as e:
            logger.error(f"Error in getPracticeInfo: {e}")
            return {
                "error": str(e),
                "guidance": "Failed to retrieve practice information. Check API connectivity and permissions."
            } 
