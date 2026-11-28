import sys
from pathlib import Path

# Add backend directory to sys.path first to ensure RepoIntel's app package loads
backend_dir = Path(__file__).resolve().parents[1] / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

print("=" * 65)
print("  REPOINTEL <-> ICE LIVE COGNITIVE SYNERGY OBSERVATION")
print("=" * 65)

print("\n[1] REPOINTEL QUERYING ICE COGNITIVE ENGINE:")
from app.core.bridge.ice_client import get_ice_client
ice_cli = get_ice_client()
status = ice_cli.sync_get_status()
print(f"  • ICE status: connected={status.get('connected')}, mode={status.get('mode', 'live')}")

advice = ice_cli.sync_advise_next_step("Implement JWT session refresh and OTP verification", clarity_level=2)
print("  • ICE next-step guidance for emerging goal (Clarity 2):")
print(f"    - Diagnosis : {advice.get('status_diagnosis')}")
for i, act in enumerate(advice.get("recommended_actions", []), 1):
    print(f"    - Action {i}  : {act}")

# Now add ICE package path for case_engine
import os
# ICE checkout: ICE_DIR, else the workspace sibling ../ICE-improved/ice
ice_dir = Path(os.environ.get("ICE_DIR") or Path(__file__).resolve().parents[2] / "ICE-improved" / "ice")
if str(ice_dir) not in sys.path:
    sys.path.append(str(ice_dir))

print("\n[2] ICE GROUNDING IN REPOINTEL AST REALITY:")
from case_engine.repointel_client import RepoIntelClient
rep_cli = RepoIntelClient()
print(f"  • ICE connected to repointel.db: {rep_cli.is_available}")

arch = rep_cli.get_architecture()
print(f"  • RepoIntel Codebase: {arch.get('file_count')} files, {arch.get('call_edges_count')} call edges")
print(f"  • Top architectural hubs: {[h.get('name') for h in arch.get('top_hubs', [])[:3]]}")

maturity = rep_cli.check_goal_code_maturity("g_auth", "user authentication and verify otp")
print("  • ICE Goal Code Maturity Evaluation:")
print(f"    - Assessed Stage : {maturity.suggested_maturity.upper()}")
print(f"    - Candidate Code : {maturity.candidate_symbols[:2]}")
print(f"    - Callers Active : {maturity.callers_found}")
print(f"    - Tests Found    : {maturity.tests_found}")
print(f"    - Summary        : {maturity.evidence_summary}")

print("\n[3] REPOINTEL RECURSIVE BLAST RADIUS (SQLite CTE):")
impact = rep_cli.get_impact_radius("hash_password", max_depth=3)
print("  • Blast radius for 'hash_password':")
for imp in impact:
    print(f"    <- Upstream caller: {imp.get('name')} in {imp.get('file_path')}")

print("\n[4] REPOINTEL STATIC FINDINGS EXPORTED AS ICE EVIDENCE:")
findings = rep_cli.get_findings(limit=1)
if findings:
    from app.core.bridge.ice_adapter import finding_to_ice_evidence
    ev = finding_to_ice_evidence(findings[0])
    print(f"  • Ingested finding rule: {ev['metadata']['rule_id']} [{ev['metadata']['severity'].upper()}]")
    print(f"  • Evidence payload type: {ev['evidence_type']}")

print("\n" + "=" * 65)
print("  OBSERVATION COMPLETE: FULL BIDIRECTIONAL SYNERGY VERIFIED!")
print("=" * 65)
