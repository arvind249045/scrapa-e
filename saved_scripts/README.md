# saved_scripts

The live saved workflows running on the Railway deployment, exported from the
production volume at `/app/datasets/scripts`. This mirror keeps everything that
is actually running under version control.

For each workflow `<name>`:
- `<name>.py`   the code executed by `POST /scripts/<name>/run` (and the MCP
  `run_saved_script("<name>")`).
- `<name>.json` its metadata and reusable-workflow contract (description,
  workflow_spec, verification, timeout).

These files are runtime state, not part of the Docker image (the server loads
them from the volume). Re-export after publishing new workflows:

    for n in $(curl -s -H "Authorization: Bearer $TOKEN" \
        https://scrapa-mcp-production.up.railway.app/scripts | jq -r '.scripts[].name'); do
      for e in py json; do
        curl -s -H "Authorization: Bearer $TOKEN" \
          "https://scrapa-mcp-production.up.railway.app/files/scripts/$n.$e" \
          -o "saved_scripts/$n.$e"
      done
    done
