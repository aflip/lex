from flask import Flask, render_template, request, jsonify
import os
import logging
import requests
from typing import List
import time
import json
import re
from rapidfuzz import process, fuzz, utils
import html
import datetime
import functools
import threading

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Paths are anchored to this file so the app works regardless of the working directory.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

# ICD-11 API settings (override with environment variables)
ICD_API_URL = os.environ.get("ICD_API_URL", "http://localhost:8002")
ICD_RELEASE_ID = os.environ.get("ICD_RELEASE_ID", "2025-01")
ICD_REQUEST_TIMEOUT = 10  # seconds

# Serialises writes to the local JSON/JSONL data files. Re-entrant, because
# save_selection calls extract_and_save_synonyms, which is also locked.
# This only protects a single process: use one gunicorn worker, or add file locks, if you scale out.
_data_file_lock = threading.RLock()


def _serialised_writes(func):
    """Runs the decorated function while holding the data-file lock."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _data_file_lock:
            return func(*args, **kwargs)

    return wrapper


# Load Terms and Synonym map
TERMS_FILE_PATH = os.path.join(DATA_DIR, "terms_expanded.txt")
ALL_TERMS = []


def load_terms():
    """Loads medical terms from the flat file into memory."""

    global ALL_TERMS
    ALL_TERMS = []
    try:
        if os.path.exists(TERMS_FILE_PATH):
            with open(TERMS_FILE_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    term = line.strip()
                    if term:  # Only process non-empty lines
                        ALL_TERMS.append(term)
            logger.info(f"Loaded {len(ALL_TERMS)} original terms.")
        else:
            logger.warning(f"Terms file not found: {TERMS_FILE_PATH}")
            ALL_TERMS = []
    except Exception as e:
        logger.error(f"Error loading terms file: {e}")
        ALL_TERMS = []


SYNONYM_MAP_FILE_PATH = os.path.join(DATA_DIR, "synonyms.json")

SYNONYM_MAP = {}


def load_synonym_map():
    """Loads the synonym map from a JSON file into memory. These are the terms that need substitution before search, or are business rules"""
    global SYNONYM_MAP
    try:
        if os.path.exists(SYNONYM_MAP_FILE_PATH):
            with open(SYNONYM_MAP_FILE_PATH, "r", encoding="utf-8") as f:
                SYNONYM_MAP = json.load(f)
            logger.info(f"Loaded synonym map from {SYNONYM_MAP_FILE_PATH}")
        else:
            logger.warning(f"Synonym map file not found: {SYNONYM_MAP_FILE_PATH}")
            SYNONYM_MAP = {}  # Ensure it's an empty dictionary
    except Exception as e:
        logger.error(f"Error loading synonym map: {e}")
        SYNONYM_MAP = {}  # Ensure it's an empty dictionary


with app.app_context():
    load_terms()
    load_synonym_map()


def lookup_synonym(term, synonym_map):
    if term in synonym_map and synonym_map[term]:
        return synonym_map[term][0]  # Return the *first* synonym
    return None


# Fuzzy Search function


def find_best_fuzzy_match(
    search_term: str,
    target_list: List[str],
    min_score: int = 80,
    scorer=fuzz.token_sort_ratio,
    processor=utils.default_process,
):
    """Finds the single best fuzzy match for a term in a list above a minimum score."""
    logger.info(
        f"Fuzzy search called for term: '{search_term}' against a list of size: {len(target_list)}"
    )
    logger.info(f"Fuzzy search min_score cutoff: {min_score}")

    if not search_term or not target_list:
        logger.warning(
            "Fuzzy search: Invalid input (empty search term or target list)."
        )
        return None, None  # Return immediately if input is invalid

    matches = process.extract(
        search_term,
        target_list,
        scorer=scorer,
        limit=2,
        score_cutoff=min_score,  # Apply the cutoff here
        processor=processor,
    )

    # Each match in the list is a tuple: (matched_term, score, index)

    # Check if the matches list is not empty AND if the best match (the first item) meets the score cutoff

    if matches and matches[0][1] >= min_score:
        # Access the matched term at matches[0][0] and the score at matches[0][1]
        matched_term = matches[0][0]
        score = matches[0][1]
        logger.info(
            f"Fuzzy search found best match: '{matched_term}' with score {score:.2f}"
        )
        return matched_term, score  # Return the matched term and its score
    else:
        # Log why no match was returned above cutoff
        if matches:
            logger.info(
                f"Fuzzy search: Best match found ('{matches[0][0]}', score {matches[0][1]:.2f}) but below cutoff {min_score} for term '{search_term}'."
            )
        else:
            logger.info(
                f"Fuzzy search: No match found above score cutoff {min_score} for term '{search_term}'."
            )
        return None, None  # No match found above the score threshold


def remove_html_tags(text):
    """ICD search returns HTML formatted data in the response JSON, which we dont need, so this removes them,"""

    if not isinstance(text, str):
        return text
    clean = re.compile("<em[^>]*>(.*?)</em>", re.DOTALL | re.IGNORECASE)
    return re.sub(clean, r"\1", text)


@_serialised_writes
def log_search_results(term, results):
    """
    Logs search results to a local JSON file with timestamps.
    Args:
        term (str): The original search term
        results (list): List of result dictionaries with code and title
    @todo:
     - Add function parameters for log file path instead of hardcoding it
     - log entry deduplication

    """
    log_file_path = os.path.join(DATA_DIR, "search_results.json")
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        # Create an entry for each result
        log_entries = []
        for result in results:
            log_entry = {
                "timestamp": timestamp,
                "search_term": term,
                "result_term": result.get("title", "N/A"),
                "result_code": result.get("code", "N/A"),
                "score": result.get("score", "N/A"),
                "synonyms": result.get("synonyms", []),  # Add synonyms to the log
            }
            log_entries.append(log_entry)

        # Append to existing JSON file or create new one
        existing_data = []
        if os.path.exists(log_file_path) and os.path.getsize(log_file_path) > 0:
            try:
                with open(log_file_path, "r", encoding="utf-8") as f:
                    existing_data = json.load(f)
            except json.JSONDecodeError:
                # Handle case where file exists but isn't valid JSON
                logger.warning(
                    f"Could not decode existing JSON in {log_file_path}, creating new file"
                )
                existing_data = []

        # Combine existing data with new entries
        combined_data = existing_data + log_entries

        # Write back to file
        with open(log_file_path, "w", encoding="utf-8") as f:
            json.dump(combined_data, f, indent=2)

        logger.info(
            f"Logged {len(results)} search results for term '{term}' to {log_file_path}"
        )

        # Also extract synonyms to a separate file for easier integration with term list
        extract_and_save_synonyms(term, results)

    except Exception as e:
        logger.error(f"Error logging search results: {str(e)}")


@_serialised_writes
def extract_and_save_synonyms(term, results):
    """
    Extracts synonyms from search results and saves them to a structured file
    for integration with the term list. This is so that we can cover more terms and get better matches.

    @todo this is a helper function and probably can be somewhere else, and not in this app

    Args:
        term (str): The original search term
        results (list): List of result dictionaries with title, code, and synonyms
    """
    synonyms_file_path = os.path.join(DATA_DIR, "extracted_synonyms.json")

    try:
        # Create entries mapping original terms to formal terms and their synonyms
        synonym_entries = []

        for result in results:
            formal_term = result.get("title", "")
            synonyms = result.get("synonyms", [])
            code = result.get("code", "")
            score = result.get("score", 0)

            # Only include high-scoring results (likely correct matches)
            if score >= 0.8 and formal_term and (synonyms or term != formal_term):
                entry = {
                    "original_term": term,
                    "formal_term": formal_term,
                    "code": code,
                    "synonyms": synonyms,
                    "date_extracted": datetime.datetime.now().strftime("%Y-%m-%d"),
                }
                synonym_entries.append(entry)

        # Load existing data
        existing_entries = []
        if (
            os.path.exists(synonyms_file_path)
            and os.path.getsize(synonyms_file_path) > 0
        ):
            try:
                with open(synonyms_file_path, "r", encoding="utf-8") as f:
                    existing_entries = json.load(f)
            except json.JSONDecodeError:
                logger.warning(
                    f"Could not decode existing JSON in {synonyms_file_path}, creating new file"
                )
                existing_entries = []

        # Merge with existing data, avoiding duplicates
        # Create a set of unique identifiers for existing entries
        existing_keys = {
            f"{entry['original_term']}|{entry['formal_term']}|{entry['code']}"
            for entry in existing_entries
        }

        # Only add new entries that don't exist
        for entry in synonym_entries:
            entry_key = (
                f"{entry['original_term']}|{entry['formal_term']}|{entry['code']}"
            )
            if entry_key not in existing_keys:
                existing_entries.append(entry)
                existing_keys.add(entry_key)

        # Write back to file
        with open(synonyms_file_path, "w", encoding="utf-8") as f:
            json.dump(existing_entries, f, indent=2)

        if synonym_entries:
            logger.info(
                f"Extracted {len(synonym_entries)} synonym mappings from search results for '{term}'"
            )

    except Exception as e:
        logger.error(f"Error extracting and saving synonyms: {str(e)}")


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/autocomplete")
def autocomplete():
    """
    not the best autocomplete, just based off some heuristics and common search patterns for diagnosis search, should be replaced with whatever frontend method is most suitable.
    """

    query = request.args.get("query", "").lower().strip()
    logger.info(f"Autocomplete request for query: '{query}'")

    suggestions = []
    min_chars = 2  # Minimum characters to trigger autocomplete

    if query and len(query) >= min_chars:
        # 1. Exact prefix matching (for terms starting with the entire query)
        prefix_matches = [term for term in ALL_TERMS if term.lower().startswith(query)]

        # 2. Contains matching (for multi-word terms where query might be in the middle)
        # This helps find terms like "diabetes mellitus" when user types "mellitus"
        contains_matches = []
        if len(prefix_matches) < 5:
            contains_matches = [
                term
                for term in ALL_TERMS
                if query in term.lower() and term not in prefix_matches
            ]

        # 3. Word-based matching for multi-word queries
        word_matches = []
        if len(prefix_matches) + len(contains_matches) < 5:
            words = query.split()
            if len(words) > 1:
                # Get the last word if it's long enough
                last_word = words[-1]
                if len(last_word) >= min_chars:
                    # Find terms containing the last word
                    word_matches = [
                        term
                        for term in ALL_TERMS
                        if last_word in term.lower().split()
                        and term not in prefix_matches
                        and term not in contains_matches
                    ]

        # Combine all matches, prioritizing prefix matches
        suggestions = prefix_matches + contains_matches + word_matches

        # Log the number of matches for each strategy
        logger.info(
            f"Autocomplete found {len(prefix_matches)} prefix matches, "
            f"{len(contains_matches)} contains matches, and {len(word_matches)} word matches"
        )

    # Limit suggestions to avoid overwhelming the user
    suggestions = suggestions[:20]

    return jsonify(suggestions)


def perform_icd_search(search_term):
    """
    Performs a direct search against the ICD-11 API for the given term.

    Args:
        search_term (str): The term to search for.

    Returns:
        tuple: A tuple containing:
            - list: Raw ICD-11 API results (list of dictionaries).
            - float: The highest score from the results.
            - bool: True if the search was successful, False otherwise.
    """
    base_url = f"{ICD_API_URL}/icd/release/11"

    release_id = ICD_RELEASE_ID
    linearization_name = "mms"
    endpoint = f"{base_url}/{release_id}/{linearization_name}/search"

    headers = {
        "API-Version": "v2",
        "Accept-Language": "en",
        "Content-Type": "application/json",
    }
    params = {
        "q": search_term,
        "flatResults": True,
        "medicalCodingMode": True,
        "useFlexisearch": True,
        "limit": 10,
    }

    try:
        response = requests.get(
            endpoint, headers=headers, params=params, timeout=ICD_REQUEST_TIMEOUT
        )
        response.raise_for_status()
        api_data = response.json()
        if api_data and api_data.get("destinationEntities"):
            raw_icd_results = api_data["destinationEntities"]
            if raw_icd_results:
                highest_score = max(
                    [entity.get("score", -1) for entity in raw_icd_results]
                )
                logger.info(
                    f"ICD search for '{search_term}' returned {len(raw_icd_results)} results. Highest score: {highest_score}"
                )

                return raw_icd_results, highest_score, True
            else:
                logger.info(f"ICD search for '{search_term}' returned no results.")
                return [], -1, True  # Indicate successful search but no results
        else:
            logger.warning(
                f"ICD API returned unexpected data format for '{search_term}': {api_data}"
            )
            return [], -1, False  # Indicate API returned unexpected data

    except requests.exceptions.RequestException as e:
        logger.error(f"Error during ICD API request for '{search_term}': {e}")
        return [], -1, False


def find_fuzzy_matches(search_term, all_terms, min_score=80):
    """
    Finds the best fuzzy match for the given term in the list of all terms.

    Args:
        search_term (str): The term to search for.
        all_terms (list): A list of all possible medical terms.
        min_score (int): The minimum score for a match to be considered valid, 80 is a good score, lower increases false positives.

    Returns:
        tuple: A tuple containing the best match and its score, or (None, None) if no good match is found.
    """
    best_match, best_score = find_best_fuzzy_match(search_term, all_terms, min_score)
    return best_match, best_score


@app.route("/search_icd", methods=["POST"])
def search_icd():
    data = request.get_json(silent=True) or {}
    search_term = str(data.get("term", "")).strip()
    original_search_term = search_term

    if not search_term:
        return "<div class='alert alert-warning'>Please enter a search term.</div>", 400

    # Split the search term by commas, "and", and "with"
    delimiters = [",", " and ", " with "]
    # creates a regular expression that matches any of the delimiters.
    regex_pattern = "|".join(map(re.escape, delimiters))
    # re.split() to split the search term by any of the delimiters defined in the regex_pattern.
    search_terms = [term.strip() for term in re.split(regex_pattern, search_term)]

    all_results_html = ""

    for term in search_terms:
        if not term:
            continue

        logger.info(
            f"Processing search term: '{term}' (from original input: '{original_search_term}')"
        )

        # --- 0. Synonym Lookup ---
        synonym = lookup_synonym(term, SYNONYM_MAP)
        if synonym:
            logger.info(f"Synonym found for '{term}': '{synonym}'")
            term = synonym
            search_source = "Synonym Lookup / ICD-11 API"
        else:
            search_source = "ICD-11 API"

        # 1. Perform Initial ICD Search on the raw input, this works 50-65% of the times, so clean up is not needed by default

        raw_icd_results_initial, highest_score_initial, initial_search_successful = (
            perform_icd_search(term)
        )

        # 2. Determine if Fuzzy Search is Needed
        trigger_fuzzy = False
        if not initial_search_successful:
            trigger_fuzzy = True
            logger.info(
                "Triggering fuzzy search: Initial search unsuccessful (API error)."
            )
        elif (
            initial_search_successful
            and highest_score_initial is not None
            and highest_score_initial
            < 1.0  # this can be modified because right now it is too stringent.
        ):
            trigger_fuzzy = True
            logger.info(
                f"Triggering fuzzy search: Highest initial score ({highest_score_initial}) is below 1.0 threshold."
            )
        else:
            logger.info(
                f"Not triggering fuzzy search: Initial search successful and highest score ({highest_score_initial}) is 1.0"
            )
        fuzzy_matched_term = None
        fuzzy_score = None
        raw_icd_results_final = raw_icd_results_initial
        final_search_source = search_source

        # Fuzzy search on synonyms as well (!! why am I doing this?!! @todo)
        synonym_fuzzy_matched_term = None
        synonym_fuzzy_score = None
        if synonym:
            synonym_fuzzy_matched_term, synonym_fuzzy_score = find_fuzzy_matches(
                synonym, ALL_TERMS, min_score=80
            )
            if synonym_fuzzy_matched_term:
                logger.info(
                    f"Fuzzy match found for synonym '{synonym}': '{synonym_fuzzy_matched_term}' with rapidfuzz score {synonym_fuzzy_score:.2f}."
                )

        if trigger_fuzzy:
            fuzzy_matched_term, fuzzy_score = find_fuzzy_matches(
                term, ALL_TERMS, min_score=80
            )

            # If a fuzzy match was found for the synonym, and it has a better score, use that instead
            if synonym_fuzzy_matched_term and (
                synonym_fuzzy_score > fuzzy_score if fuzzy_score else True
            ):
                fuzzy_matched_term = synonym_fuzzy_matched_term
                fuzzy_score = synonym_fuzzy_score
                term = synonym  # make sure the search term presented is the synonym
                logger.info(
                    f"Using synonym fuzzy match '{fuzzy_matched_term}' with score {fuzzy_score:.2f} instead of original term's fuzzy match."
                )

            if fuzzy_matched_term:
                logger.info(
                    f"Fuzzy match found: '{fuzzy_matched_term}' with rapidfuzz score {fuzzy_score:.2f}. Retrying ICD API search."
                )

                # Retry ICD API Search with Fuzzy Matched Term
                search_term_for_api = fuzzy_matched_term
                final_search_source = f"Fuzzy Match: '{term}' -> '{search_term_for_api}' (Score: {fuzzy_score:.2f}) / ICD-11 API"

                raw_icd_results_retry, highest_score_retry, retry_search_successful = (
                    perform_icd_search(search_term_for_api)
                )

                if retry_search_successful and raw_icd_results_retry:
                    raw_icd_results_final = raw_icd_results_retry
                    logger.info("Using results from fuzzy retry search.")
                else:
                    logger.info(
                        "Fuzzy retry search found no results. Displaying initial results."
                    )

            else:
                logger.info("Fuzzy search did not find a good match.")

        # 4. Filter for Exact Matches (Score 1.0)
        exact_matches = [
            entity
            for entity in raw_icd_results_initial
            if entity.get("score", 0) == 1.0
        ]

        if exact_matches:
            raw_icd_results_final = exact_matches
            final_search_source = "ICD-11 API (Exact Match)"
            logger.info("Exact matches found, filtering results.")
            trigger_fuzzy = False
        else:
            if trigger_fuzzy:
                logger.info("No exact matches found, using fuzzy search results.")
            else:
                logger.info("No exact matches found, displaying initial results.")

        #  5. Process and Clean Final Results to Display
        processed_matches = []
        # Limit to the top 5 results BEFORE processing
        limited_results = raw_icd_results_final[:5]
        if limited_results:
            for entity in limited_results:
                code = entity.get("theCode", "N/A")
                raw_title = entity.get("title", "N/A")
                score = entity.get("score", "N/A")
                synonyms = []

                if entity.get("matchingPVs"):
                    for pv in entity["matchingPVs"]:
                        if pv.get("propertyId") == "Synonym":
                            raw_label = pv.get("label", "").strip()
                            if raw_label:
                                synonyms.append(remove_html_tags(raw_label))

                processed_matches.append(
                    {
                        "code": code,
                        "title": remove_html_tags(raw_title),
                        "score": score,
                        "synonyms": synonyms,
                        "original_term": term,
                    }
                )
            log_search_results(term, processed_matches)

        #  6. Generate HTML to display results
        results_html = ""

        # Everything interpolated below comes from user input or the ICD API, so escape it.
        safe_term = html.escape(term)
        safe_fuzzy_term = html.escape(fuzzy_matched_term or "")
        safe_source = html.escape(final_search_source)

        # Message if fuzzy search was triggered and a fuzzy match was found
        if trigger_fuzzy and fuzzy_matched_term:
            results_html += f"<div class='alert alert-info'>No direct match found for '{safe_term}' or score was low. Showing results for the closest match: <strong>{safe_fuzzy_term}</strong> (Fuzzy Score: {fuzzy_score:.2f}).</div>"
        # Message if no results were found AT ALL
        elif not processed_matches:
            results_html += f"<div class='alert alert-warning'>No ICD-11 codes found for: <strong>{safe_term}</strong> (after synonym lookup).</div>"
        elif exact_matches:
            results_html += f"<div class='alert alert-success'>Exact matches found for: <strong>{safe_term}</strong>.</div>"

        if processed_matches:
            results_html += (
                f"<h5>Results for '{safe_term}' (Source: {safe_source})</h5>"
            )
            results_html += "<ul class='list-group'>"

            for i, match in enumerate(processed_matches):
                synonyms_json_string = json.dumps(match.get("synonyms", []))
                synonyms_escaped = html.escape(synonyms_json_string)

                data_attrs = f"data-code='{html.escape(match.get('code', ''))}' data-title='{html.escape(match.get('title', ''))}' data-original-term='{html.escape(match.get('original_term', ''))}' data-synonyms='{synonyms_escaped}'"

                synonyms_html = ""
                if match.get("synonyms"):
                    synonyms_html = (
                        "<br><small class='text-muted'>Synonyms: "
                        + ", ".join(html.escape(s) for s in match["synonyms"])
                        + "</small>"
                    )

                item_class = "list-group-item"
                if final_search_source != "Custom Mapping":
                    try:
                        score_val = float(match.get("score", -1))
                        if score_val >= 0.95:
                            item_class += " list-group-item-success"
                        elif score_val >= 0.8:
                            item_class += " list-group-item-info"
                        elif score_val >= 0.5:
                            item_class += " list-group-item-warning"
                        else:
                            item_class += " list-group-item-danger"
                    except (ValueError, TypeError):
                        pass
                else:
                    item_class += " list-group-item-primary"

                results_html += f"""
                <li class="{item_class} d-flex justify-content-between align-items-center">
                    <div>
                        <strong>{html.escape(match.get("code", "N/A"))}</strong>: {html.escape(match.get("title", "N/A"))}
                        {synonyms_html}
                         <br><small class="text-muted">Score: {html.escape(str(match.get("score", "N/A")))}</small>
                    </div>
                    <div class="form-check">
                        <input class="form-check-input icd-select-checkbox" type="checkbox" value="{html.escape(match.get("code", ""))}" id="icdCheckbox{i}" {data_attrs}>
                        <label class="form-check-label" for="icdCheckbox{i}">Select</label>
                    </div>
                </li>
                """
            results_html += "</ul>"

        all_results_html += results_html

    return all_results_html


# save_selection endpoint to handle saving manually selected terms
@app.route("/save_selection", methods=["POST"])
@_serialised_writes
def save_selection():
    data = request.get_json(silent=True) or {}
    original_term = str(data.get("original_term", ""))
    selected_icds = data.get(
        "selected_icds", []
    )  # This list now contains {code, title, synonyms}
    fuzzy_matched_term = data.get("fuzzy_matched_term", None)
    was_fuzzy = data.get("was_fuzzy", False)

    # Allow saving an empty list of selected_icds if original_term is provided
    # This handles clearing selections for a term.
    if not original_term:
        logger.warning("Received save request with missing original term.")
        return jsonify({"status": "error", "message": "Missing original term"}), 400

    storage_file_path = os.path.join(DATA_DIR, "saved_selections.jsonl")

    try:
        record = {
            "original_term": original_term,
            "selected_icds": selected_icds,  # Save the list including code, title, and synonyms
            "timestamp": time.time(),
            "was_fuzzy": was_fuzzy,
            "fuzzy_matched_term": fuzzy_matched_term if was_fuzzy else None,
        }

        with open(storage_file_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

        logger.info(
            f"Saved selection record for '{original_term}' ({len(selected_icds)} ICDs selected)."
        )
        if was_fuzzy:
            logger.info(
                f"Saved record used fuzzy match: Original='{original_term}', Fuzzy='{fuzzy_matched_term}'"
            )

        # If user is explicitly selecting ICDs, also add to synonym extraction
        if selected_icds:
            try:
                # Convert selected_icds format to the format expected by extract_and_save_synonyms
                formatted_results = []
                for icd in selected_icds:
                    formatted_results.append(
                        {
                            "title": icd.get("title", ""),
                            "code": icd.get("code", ""),
                            "synonyms": icd.get("synonyms", []),
                            "score": 1.0,  # User-selected entries get highest score
                        }
                    )

                # Extract synonyms from user-selected ICDs
                extract_and_save_synonyms(original_term, formatted_results)
                logger.info(
                    f"Added user-selected ICD terms to synonym extraction for '{original_term}'"
                )
            except Exception as e:
                logger.warning(
                    f"Error extracting synonyms from user selection: {str(e)}"
                )

        message = (
            "Selection history updated!"
            if selected_icds
            else f"History cleared for '{original_term}'."
        )
        return jsonify({"status": "success", "message": message})

    except Exception as e:
        logger.error(f"Error saving selection: {str(e)}")
        return jsonify({"status": "error", "message": f"Failed to save: {str(e)}"}), 500


# --- Startup / Initialization ---
if __name__ == "__main__":
    # Load terms and mappings on startup
    with app.app_context():  # Use app context if load_terms/load_custom_mappings need it (e.g. for extensions)
        load_terms()
        load_synonym_map()

    # The Dockerized ICD-11 API must be reachable at ICD_API_URL.
    logger.info(f"Starting Flask app. Expecting the ICD-11 API at {ICD_API_URL}")
    # Debug mode exposes the Werkzeug debugger (remote code execution if reachable), so it is opt-in.
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
