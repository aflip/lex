# ICD-11 Search Application

This application provides a user interface for searching medical terms and retrieving their corresponding ICD-11 (International Classification of Diseases, 11th Revision) codes.

## Requirements

- Python 3.13 (see `.python-version`)
- Docker, to run the WHO ICD-11 API container

### 1. Install and Launch the ICD-11 API Container

```bash
docker pull whoicd/icd-api
docker run -d --name icd-api -p 8002:80 -e acceptLicense=true -e saveAnalytics=true whoicd/icd-api
```

The `acceptLicense=true` environment variable is **mandatory** for the service to function. `saveAnalytics` sends anonymous reports to WHO about usage, it is optional.

### 2. Prepare the data directory

The `data/` directory is git-ignored because it holds local search logs and a term list that must not be published. Only placeholder files are tracked.

To try the app with the placeholder term list:

```bash
cp data/terms_expanded.example.txt data/terms_expanded.txt
```

Replace `data/terms_expanded.txt` with your own licensed term list. The app also reads `data/synonyms.json` (optional) and writes `search_results.json`, `extracted_synonyms.json` and `saved_selections.jsonl` into `data/` at runtime.

### 3. Run the Flask Application

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
flask run
```

The app is then served at http://127.0.0.1:5000.

Configuration is read from environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `ICD_API_URL` | `http://localhost:8002` | Base URL of the ICD-11 API container |
| `ICD_RELEASE_ID` | `2025-01` | ICD-11 release used for searches |
| `PORT` | `5000` | Port when started with `python app.py` |
| `FLASK_DEBUG` | unset | Set to `1` to enable the debugger. Development only, never on a shared network |

## Updating dependencies

`requirements.txt` is compiled from `requirements.in`. To upgrade:

```bash
uv pip compile requirements.in --python-version 3.13 --upgrade -o requirements.txt
```

## Security notes

- Search input and ICD API content are HTML-escaped before rendering.
- The app has no authentication. Run it on a trusted machine or behind an authenticated reverse proxy.
- Runtime data files are written without cross-process locking. Run a single gunicorn worker if you deploy with gunicorn.

## License

Licensed under the GNU Affero General Public License v3.0. See [LICENSE](LICENSE).

The ICD-11 content itself is published by the World Health Organization and is subject to its own licence and terms of use. This repository does not include WHO content.
