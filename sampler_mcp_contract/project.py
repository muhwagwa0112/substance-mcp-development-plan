from substance_mcp_common.protocol import spec, STRING, BOOL

PRESERVE = {"save_current": BOOL, "save_current_as": STRING, "discard_current": BOOL}
TOOLS = [
    spec("sampler_project_get", "Read project knowledge and observed dirty state. Assets are read only when the project is confirmed and idle; an unavailable asset list is null with an explicit assets_state, not an empty project.", requires_project=False, busy_safe=True),
    spec("sampler_project_create", "Create once; return a job requiring both the expected active path with a nonempty SSA and the owned Qt project header. Header-only unsaved state is not completion. Sampler 6.0.4 public creation is refused before preservation or mutation because it produced an invalid document and a later native crash; use native Custom Project and complete New Material with Adobe Standard Material. Never retries the mutation.",
         {"name": STRING, "path": STRING, **PRESERVE}, ("name", "path"), mutates=True, requires_project=False),
    spec("sampler_project_recover_created", "Recover an earlier unconfirmed create only with explicit ownership confirmation and an exact exposed Qt project-header witness. Refused in Sampler 6.0.4: a named header cannot prove the empty document from public creation is valid. Performs no create/save/assets call.",
         {"name": STRING, "path": STRING, "confirm_owned_creation": BOOL},
         ("name", "path", "confirm_owned_creation"), mutates=True, requires_project=False),
    spec("sampler_project_open", "Open an SSA project, invalidating old document references after replacement.",
         {"path": STRING, **PRESERVE}, ("path",), mutates=True, requires_project=False),
    spec("sampler_project_confirm_open", "Confirm a timed-out owned project_open job after its native recovery/resource-update dialog is resolved. Requires the same document, expected native path and unobstructed project header. Replays no open or write; invalidates provisional refs and enables asset access. The prior job remains outcome_unknown.",
         {"job_id": STRING}, ("job_id",), requires_project=False, busy_safe=True),
    spec("sampler_project_save", "Start one save and return a job confirming the changed SSA file across GUI ticks.", mutates=True),
    spec("sampler_project_save_as", "Queue SSA save_as and return a job checking active path and a changed, stable, nonempty file. Changes active path; never a detached backup.",
         {"path": STRING, "overwrite": BOOL}, ("path",), mutates=True),
]
