import os,shlex,subprocess,tempfile,unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
class PackagingTests(unittest.TestCase):
    def test_runtime_copy_sources_exist_in_the_actual_docker_context(self):
        for line in (ROOT/'Dockerfile').read_text().splitlines():
            if not line.startswith('COPY ') or '--from=' in line:continue
            pieces=[p for p in shlex.split(line)[1:] if not p.startswith('--')]
            for source in pieces[:-1]:self.assertTrue((ROOT/source).exists(),source)
    def test_normal_runtime_cannot_boot_a_missing_or_foreign_world(self):
        with tempfile.TemporaryDirectory() as directory:
            env={**os.environ,'PZ_DATA_DIR':directory,'GAAS_REQUIRE_WORLD_MARKER':'true','GAAS_WORLD_ID':'owned-world','SERVER_NAME':'owned-world','ADMIN_PASSWORD':'TEST','SERVER_PASSWORD':'TEST','RCON_PASSWORD':'TEST'}
            result=subprocess.run(['bash',str(ROOT/'scripts/start-server.sh')],env=env,capture_output=True,text=True)
            self.assertNotEqual(result.returncode,0);self.assertIn('refusing an empty-world fallback',result.stderr);self.assertFalse((Path(directory)/'Zomboid').exists())
