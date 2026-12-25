"""
MCP tools: search_jobs, search_us_jobs, get_job_details, list_saved_jobs
Integrates with OpenWeb Ninja's JSearch API: https://api.openwebninja.com/jsearch/search-v2
"""
import json
from typing import Optional, Union

import httpx
from sqlmodel import select

from server.agents.cv_store import normalize_optional_str
from server.app import mcp
from server.config import settings
from server.db.models import Job
from server.db.session import get_session
from server.utils import coerce_optional_bool


def _map_job_payload(payload: dict) -> dict:
    """Maps a single JSearch API job object onto our Job table's columns."""
    is_remote = payload.get("job_is_remote")
    if is_remote is None and payload.get("work_arrangement"):
        is_remote = payload["work_arrangement"] == "remote"

    return {
        "external_job_id": payload.get("job_id"),
        "title": payload.get("job_title") or "Untitled",
        "company": payload.get("employer_name") or "Unknown",
        "location": payload.get("job_location"),
        "employment_type": payload.get("job_employment_type"),
        "is_remote": is_remote,
        "description": payload.get("job_description") or "",
        "apply_link": payload.get("job_apply_link"),
        "source": payload.get("job_publisher"),
        "salary_min": payload.get("job_min_salary"),
        "salary_max": payload.get("job_max_salary"),
        "salary_currency": payload.get("job_salary_currency"),
        "posted_at": payload.get("job_posted_at"),
        "raw_json": json.dumps(payload),
    }


@mcp.tool()
def search_jobs(
    query: str,
    country: str = "us",
    language: str = "en",
    remote_only: Union[bool, str, None] = False,
    date_posted: Optional[str] = None,
) -> dict:
    """
    Search for job postings via JSearch (aggregates Google for Jobs, LinkedIn,
    Indeed, Glassdoor, ZipRecruiter, and more) and save new results locally.

    Args:
        query: Search query. Always include a location in the text itself for
            good results, e.g. "AI engineer in Lahore" or "remote python
            developer", rather than just "AI engineer" alone — that's how the
            underlying Google for Jobs index expects queries. You can also
            filter to a single job board by appending "via linkedin",
            "via indeed", etc. to the query text.
        country: ISO country code (default "us"). Set this to match the
            query's location for non-US searches, e.g. "pk" for Pakistan.
        language: Language code for results (default "en").
        remote_only: True for remote/work-from-home jobs only. False (the
            default) includes onsite and hybrid jobs too — to search for
            onsite roles, just leave this False and put "onsite" in the
            query text itself if needed (e.g. "AI engineer onsite in Lahore"),
            rather than trying to pass "onsite" as a value here.
        date_posted: Optional recency filter: "today", "3days", "week", or "month".

    Returns:
        A dict with how many jobs were found, how many were newly saved vs.
        already in the database (deduped by JSearch's own job id), and a
        list of the newly saved jobs (id, title, company, location, apply_link).
    """
    if not settings.JSEARCH_API_KEY or "your_" in settings.JSEARCH_API_KEY:
        raise RuntimeError(
            "JSEARCH_API_KEY is not set in .env. Get a key at "
            "https://app.openwebninja.com/api/jsearch and add it to .env."
        )

    country = normalize_optional_str(country) or "us"
    language = normalize_optional_str(language) or "en"
    date_posted = normalize_optional_str(date_posted)

    # remote_only is a soft filter, not essential to the search — if the
    # model sends something we can't interpret as a boolean (e.g. "onsite",
    # a genuine misunderstanding of what this parameter means rather than a
    # null placeholder), don't fail the whole search over it. Fall back to
    # the default instead of raising.
    try:
        remote_only = coerce_optional_bool(remote_only, default=False)
    except ValueError:
        remote_only = False

    params: dict = {"query": query, "country": country, "language": language}
    if remote_only:
        params["work_from_home"] = "true"
    if date_posted:
        params["date_posted"] = date_posted

    response = httpx.get(
        f"{settings.JSEARCH_BASE_URL}/search-v2",
        params=params,
        headers={"x-api-key": settings.JSEARCH_API_KEY},
        timeout=30.0,
    )

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise RuntimeError(
            f"JSearch API returned HTTP {response.status_code}. "
            f"Raw response: {response.text[:1000]}"
        ) from e

    payload = response.json()

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"Unexpected JSearch API response — expected a JSON object, got "
            f"{type(payload).__name__}: {str(payload)[:1000]}"
        )

    raw_data = payload.get("data", [])

    # The API's actual response nests the job list one level deeper than the
    # published docs sample shows: {"data": {"jobs": [...], "cursor": "..."}}
    # rather than {"data": [...]}. Handle both shapes defensively in case this
    # changes again.
    if isinstance(raw_data, list):
        jobs_data = raw_data
    elif isinstance(raw_data, dict):
        jobs_data = raw_data.get("jobs", [])
    else:
        jobs_data = []

    if not isinstance(jobs_data, list):
        raise RuntimeError(
            f"Unexpected job list shape in JSearch response — expected a list, got "
            f"{type(jobs_data).__name__}: {str(jobs_data)[:1000]}. "
            f"Full response: {str(payload)[:1000]}"
        )

    return _save_jobs(query, [_map_job_payload(job) for job in jobs_data
                              if isinstance(job, dict) and job.get("job_id")], len(jobs_data))


@mcp.tool()
def search_us_jobs(title: str, city: Optional[str] = None, remote_only: bool = False) -> dict:
    """Search The Jobs API for a US title and save up to 25 listings locally.

    Use a plain title such as "Engineer" and a separate optional US city.
    Demo mode searches a daily US sample without credentials. Only use this
    tool when the user requests it. Account mode uses the user's plan.
    """
    if not title.strip():
        raise ValueError("Provide a job title.")
    params = {"title": title.strip(), "limit": "25"}
    city = normalize_optional_str(city)
    if city:
        params["city"] = city.strip()
    if remote_only:
        params["remote"] = "true"

    headers = {}
    mode = settings.THEJOBSAPI_MODE
    if mode == "demo":
        path = "demo/jobs"
    elif mode == "account":
        if not settings.THEJOBSAPI_KEY.strip():
            raise RuntimeError("Set THEJOBSAPI_KEY in .env for account searches.")
        headers["Authorization"] = f"Bearer {settings.THEJOBSAPI_KEY.strip()}"
        params.update(country="US", description="text")
        path = "jobs"
    else:
        raise ValueError("THEJOBSAPI_MODE must be demo or account.")

    response = httpx.get(f"https://api.thejobsapi.com/v1/{path}",
                         params=params, headers=headers, timeout=30.0)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise RuntimeError("Expected a jobs list from The Jobs API.")

    rows = []
    for job in payload["jobs"]:
        if not isinstance(job, dict) or not job.get("id") or not job.get("title"):
            continue
        labels = [loc["label"] for loc in job.get("locations") or []
                  if isinstance(loc, dict) and loc.get("label")]
        # The local salary fields have no period. Keep non-annual pay in raw_json.
        salary = job.get("salary") or {}
        if salary.get("period") != "YEAR":
            salary = {}
        rows.append({
            "external_job_id": f"thejobsapi:{job['id']}",
            "title": job["title"],
            "company": job.get("organization") or "Unknown",
            "location": "; ".join(labels) or None,
            "employment_type": ", ".join(job.get("employment_types") or []) or None,
            "is_remote": job.get("remote"),
            "description": job.get("description_text") or "",
            "apply_link": job.get("apply_url") or job.get("url"),
            "source": job.get("source") or "The Jobs API",
            "salary_min": salary.get("min") or None,
            "salary_max": salary.get("max") or None,
            "salary_currency": salary.get("currency"),
            "posted_at": job.get("posted_at"),
            "raw_json": json.dumps(job),
        })

    result = _save_jobs(title, rows, len(payload["jobs"]))
    result["mode"] = mode
    if mode == "demo":
        result["sample"] = payload.get("sample")
    return result


def _save_jobs(query: str, rows: list[dict], total_found: int) -> dict:
    saved = []
    skipped_existing = 0

    with get_session() as session:
        for row in rows:
            external_id = row["external_job_id"]
            existing = session.exec(
                select(Job).where(Job.external_job_id == external_id)
            ).first()
            if existing:
                skipped_existing += 1
                continue

            job = Job(**row)
            session.add(job)
            session.flush()  # populate job.id before we read it below
            saved.append({
                "id": job.id,
                "title": job.title,
                "company": job.company,
                "location": job.location,
                "apply_link": job.apply_link,
            })

    return {
        "query": query,
        "total_found": total_found,
        "newly_saved": len(saved),
        "already_in_database": skipped_existing,
        "jobs": saved,
    }


@mcp.tool()
def get_job_details(job_id: int) -> dict:
    """
    Retrieve full details for a previously saved job by its local database id
    (the "id" field returned by either search tool).

    Args:
        job_id: The local database id of the job.

    Returns:
        Full job details including the complete description.
    """
    with get_session() as session:
        job = session.get(Job, job_id)
        if not job:
            raise ValueError(f"No job found with id={job_id}. Run search_jobs first.")

        details = {
            "id": job.id,
            "title": job.title,
            "company": job.company,
            "location": job.location,
            "employment_type": job.employment_type,
            "is_remote": job.is_remote,
            "description": job.description,
            "apply_link": job.apply_link,
            "source": job.source,
            "salary_min": job.salary_min,
            "salary_max": job.salary_max,
            "salary_currency": job.salary_currency,
            "posted_at": job.posted_at,
            "fetched_at": job.fetched_at.isoformat(),
        }
        if job.external_job_id.startswith("thejobsapi:") and job.raw_json:
            pay = json.loads(job.raw_json).get("salary")
            if pay:
                details["posted_salary"] = {**pay, "min": pay.get("min") or None, "max": pay.get("max") or None}
        return details


@mcp.tool()
def list_saved_jobs(limit: int = 20) -> list[dict]:
    """
    List jobs already saved in the local database from previous searches,
    most recently fetched first.

    Args:
        limit: Max number of jobs to return (default 20).
    """
    with get_session() as session:
        jobs = session.exec(
            select(Job).order_by(Job.fetched_at.desc()).limit(limit)
        ).all()
        return [
            {
                "id": j.id,
                "title": j.title,
                "company": j.company,
                "location": j.location,
                "apply_link": j.apply_link,
            }
            for j in jobs
        ]
