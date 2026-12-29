import re
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "k8s" / "manifest.yaml"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
LOCK = ROOT / ".github" / "requirements" / "litellm-contracts.txt"

CHECKOUT_ACTION = "actions/checkout@9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0"
SETUP_PYTHON_ACTION = (
    "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1"
)


class TestLiteLLMNetworkContract(unittest.TestCase):
    def resource(self, kind, name):
        matches = [
            document
            for document in yaml.safe_load_all(MANIFEST.read_text())
            if document
            and document.get("kind") == kind
            and document.get("metadata", {}).get("name") == name
        ]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def resources(self, kind):
        return [
            document
            for document in yaml.safe_load_all(MANIFEST.read_text())
            if document and document.get("kind") == kind
        ]

    def test_litellm_repo_only_owns_the_legacy_lan_alias(self):
        """Canonical split routing is owned centrally by k8s-infra."""
        public = [
            resource
            for resource in self.resources("IngressRoute")
            if resource.get("metadata", {}).get("name") == "litellm-public"
        ]
        self.assertEqual(public, [], "the app repo must not duplicate central routing")

        lan = self.resource("IngressRoute", "litellm-lan")
        matches = [route["match"] for route in lan["spec"]["routes"]]
        self.assertEqual(matches, ["Host(`litellm.lan.e-dani.com`)"])
        self.assertNotIn("traefik-edge", lan["spec"].get("ingressClassName", ""))

    def test_every_litellm_request_timeout_is_600_seconds(self):
        config = self.resource("ConfigMap", "litellm-config")["data"]["config.yaml"]
        parsed = yaml.safe_load(config)
        self.assertEqual(parsed["litellm_settings"]["request_timeout"], 600)
        self.assertEqual(parsed["router_settings"]["timeout"], 600)
        model_list = parsed["model_list"]
        self.assertGreater(len(model_list), 0)
        # 600 s es la regla; una excepción por modelo se DECLARA aquí con su
        # motivo, no se cuela en el manifest en silencio.
        #   qwen38-flash-next = 600 (20-09-2026 los 240; DGX-2205, 12-12-2026, Dani): el
        #   residente vuelve a la regla. Los 240 cortaban tráfico VIVO: en este pin
        #   `timeout` es timeout de lectura de httpx (máximo SIN bytes), no duración
        #   total, y con el motor al techo de admisión el prefill en cola calla más de
        #   240 s (13 cortes medidos el 12-12 con 10 en vuelo y ningún 429). Lleva
        #   `stream_timeout: 600` explícito — mismo presupuesto, aparte por si la mesa
        #   lo baja tras medir el TTFT. Detalle y citas en la entrada del manifest.
        #   correo-clasificador = 6 (13-10-2026, DGX-874): el residente con un
        #   respaldo que SI llega a tiempo para el clasificador de correo de
        #   Synapse, que corta a los 30 s. Con los 240 s del residente el salto a
        #   alibaba-q38-flash no llegaba nunca (182 intentos fallidos para 37
        #   correos el 12-10). Va con num_retries 0; lo fija
        #   tests/test_correo_clasificador_alias_contract.py.
        #   bge-m3-mac = 60, bge-reranker-mac / stt-turbo-mac = 120 (09-11-2026,
        #   INFRA-1243): respaldos en mac-casa, que puede estar dormido; con 600 s
        #   el fallback colgaria al cliente diez minutos en vez de fallar como sin
        #   respaldo. Mismos topes que el nginx de bge-failover y el rerank de Hindsight.
        #   alibaba-* = 60 (17-11-2026, Dani): token-plan.ap-southeast-1 tiene
        #   stall medidos (ráfagas de "Connection error" sin fallback); con 600 s
        #   un stall colgaba al cliente diez minutos. Sanos se miden 1.2-1.8 s.
        #   deepseek-v4-flash-0731, -0731-loc, deepseek-v4.1-flash = 300
        #   (25-11-2026, DGX-1826, Dani): la pasarela LiteLLM de CloudBlue por el
        #   puente de mac-cb (100.125.62.10:8720). El Mac puede estar dormido o sin
        #   VPN: con 600 s el cliente esperaria diez minutos para el mismo error;
        #   300 s sigue cubriendo un turno largo de Claude Code. Van con num_retries 0
        #   y stream_timeout 300; lo fija tests/test_cloudblue_gateway_aliases_contract.py.
        #   deepseek-v4.1-flash-1214 = 300 (15-12-2026, DO-33428): el mismo puente y las
        #   mismas reglas que sus tres hermanos (el -1017 salio el 15-12, DGX-2249).
        excepciones = {
            "correo-clasificador": 6,
            # DGX-2264 C9: el mismo clasificador cuando el perfil es llm-ds (el DeepSeek de casa).
            "correo-clasificador-ds": 6,
            # INFRA-2075: y con creative (el DeepSeek EXL3).
            "correo-clasificador-exl3": 6,
            "bge-m3-mac": 60,
            "bge-reranker-mac": 120,
            "stt-turbo-mac": 120,
            "alibaba-q4-max": 60,
            "alibaba-q38-flash": 60,
            "alibaba-q38-max": 60,
            "alibaba-q37-plus": 60,
            "alibaba-q37-max": 60,
            "alibaba-q36-flash": 60,
            "alibaba-dsv41-fl": 60,
            "alibaba-ds41f1214": 60,
            "alibaba-dsv4-pro": 60,
            "alibaba-dsv4f0731": 60,
            "alibaba-glm-54": 60,
            "alibaba-glm-53": 60,
            "alibaba-glm-52": 60,
            # INFRA-2208: los dos alias nuevos del plan, mismo presupuesto que sus hermanos.
            "alibaba-qwen4-35b-a3b": 60,
            "alibaba-happywan": 60,
            "deepseek-v4-flash-0731": 300,
            "deepseek-v4-flash-0731-loc": 300,
            "deepseek-v4.1-flash": 300,
            "deepseek-v4.1-flash-1214": 300,
        }
        for entry in model_list:
            params = entry.get("litellm_params", {})
            if "timeout" not in params:
                continue
            esperado = excepciones.get(entry["model_name"], 600)
            self.assertEqual(
                params["timeout"],
                esperado,
                f"{entry['model_name']}: timeout {params['timeout']} s, la regla es {esperado} s "
                "(una excepción nueva se declara en `excepciones` con su motivo)",
            )
            # `stream_timeout` (DGX-2205) es el mismo presupuesto pero para el silencio de
            # un stream; donde está declarado tiene que valer lo mismo que `timeout`, o el
            # manifiesto está diciendo dos cosas distintas del mismo alias.
            if "stream_timeout" in params:
                self.assertEqual(
                    params["stream_timeout"],
                    esperado,
                    f"{entry['model_name']}: stream_timeout {params['stream_timeout']} s "
                    f"con timeout {esperado} s",
                )

    def test_litellm_uses_service_networking_without_a_host_port(self):
        deployment = self.resource("Deployment", "litellm")
        pod_template = deployment["spec"]["template"]
        pod_spec = pod_template["spec"]
        containers = pod_spec["containers"]
        litellm = next(
            container for container in containers if container["name"] == "litellm"
        )

        self.assertFalse(pod_spec.get("hostNetwork", False))
        self.assertIn({"name": "http", "containerPort": 4000}, litellm["ports"])
        self.assertTrue(
            all(
                "hostPort" not in port
                for container in containers
                for port in container.get("ports", [])
            )
        )

        service = self.resource("Service", "litellm")
        service_spec = service["spec"]
        deployment_selector = deployment["spec"]["selector"]["matchLabels"]
        pod_labels = pod_template["metadata"]["labels"]

        # El selector del Deployment debe estar contenido en las etiquetas del
        # pod (desde INFRA-1746 la plantilla lleva ademas la etiqueta comun de
        # celda que ven los Services).
        self.assertTrue(deployment_selector.items() <= pod_labels.items(),
                        f"selector {deployment_selector} no esta en {pod_labels}")
        # INFRA-2046: el Service de entrada es el del nginx litellm-failover.
        self.assertEqual(service_spec["selector"], {"app": "litellm-failover"})
        self.assertEqual(service_spec.get("type", "ClusterIP"), "ClusterIP")
        self.assertNotEqual(service_spec.get("clusterIP"), "None")
        self.assertNotIn("externalIPs", service_spec)
        self.assertNotIn("externalName", service_spec)
        self.assertNotIn("loadBalancerIP", service_spec)
        self.assertTrue(
            all("nodePort" not in port for port in service_spec["ports"])
        )

        http_port = next(
            port for port in service_spec["ports"] if port["name"] == "http"
        )
        self.assertEqual(http_port["port"], 4000)
        self.assertEqual(http_port["targetPort"], 4000)

    def test_ci_job_is_pinned_and_runs_the_whole_contract_suite(self):
        """El job sigue pineado por SHA, y ahora corre la suite entera.

        Reescrito 2026-08-10. Este test exigia el job `litellm-network-contract`,
        que instalaba solo PyYAML y corria UN fichero por unittest. Todo lo que usa
        fixtures de pytest quedaba sin ejecutar, o sea el resto de los contratos:
        asi es como tres de ellos estuvieron rojos desde el corte a DeepSeek sin que
        nadie lo viera, incluido uno que asertaba 4 backends habiendo ya 5.

        Lo que este test protege sigue siendo lo mismo — runner fijo, acciones
        pineadas por SHA de 40 hex, deps con --require-hashes — solo cambia el
        alcance de lo que se ejecuta.

        2026-08-13: el runner fijo pasa de ubuntu-24.04 a arc-k8s. Lo que se
        protege aqui es que este PINEADO, no que sea de GitHub: arc-k8s es el
        pool propio de la org, con nodeSelector kubernetes.io/arch=amd64, asi
        que el guard de x86_64 de mas abajo sigue valiendo. No hay motivo de red
        en esta eleccion — los contratos de este fichero se leen de los YAML del
        repo, no salen a la red.

        INFRA-1996: arc-k8s-light (tambien sauvage, amd64), con 20 min porque alli la
        CPU es mas lenta.

        INFRA-2381 (INFRA-2089): el repo es publico y la suite no usa secretos ni red
        de casa, asi que vuelve a un runner de GitHub (x86_64).
        """
        workflow = yaml.safe_load(WORKFLOW.read_text())
        job = workflow["jobs"]["litellm-contracts"]
        steps = job["steps"]

        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["timeout-minutes"], 20)
        checkout = next(step for step in steps if step.get("uses") == CHECKOUT_ACTION)
        self.assertEqual(checkout["with"], {"persist-credentials": False})
        action_uses = [step["uses"] for step in steps if "uses" in step]
        self.assertEqual(action_uses, [CHECKOUT_ACTION, SETUP_PYTHON_ACTION])
        for action in action_uses:
            reference = action.rsplit("@", 1)[1]
            self.assertRegex(reference, re.compile(r"^[0-9a-f]{40}$"))

        setup_python = next(
            step for step in steps if step.get("uses") == SETUP_PYTHON_ACTION
        )
        self.assertEqual(setup_python["with"]["python-version"], "3.12")

        run_commands = [step["run"] for step in steps if "run" in step]
        self.assertIn('test "$(uname -m)" = "x86_64"', run_commands)
        self.assertIn(
            "python -m pip install --require-hashes --only-binary=:all: "
            "-r .github/requirements/litellm-contracts.txt",
            run_commands,
        )
        # La suite ENTERA, no un fichero. Un `pytest <ruta concreta>` aqui volveria
        # a dejar contratos sin ejecutar.
        self.assertIn("python -m pytest tests/ -q", run_commands)

        # El lock: lo que importa es que TODO paquete este clavado a una version
        # exacta con su sha256, no cual es cual. Antes se asertaba el contenido
        # literal (dos lineas, solo PyYAML), que es lo que hacia imposible anadir
        # pytest sin tocar el test -- y sin pytest la suite no se podia correr.
        lock_text = LOCK.read_text()
        paquetes = re.findall(r"(?m)^([A-Za-z0-9_.-]+)==([^ \\]+) \\\n\s+--hash=sha256:([0-9a-f]{64})$",
                              lock_text)
        self.assertIn("pytest", [n for n, _, _ in paquetes],
                      "sin pytest en el lock el job no puede correr la suite")
        self.assertIn("PyYAML", [n for n, _, _ in paquetes])
        # Cada entrada `nombre==version` del fichero tiene que haber encajado con el
        # patron de arriba, es decir llevar su hash pegado.
        self.assertEqual(len(paquetes), len(re.findall(r"(?m)^[A-Za-z0-9_.-]+==", lock_text)))
        self.assertTrue(lock_text.endswith("\n"))
        # Ni rangos, ni comodines, ni requirements anidados: --require-hashes lo
        # rechazaria, pero mejor fallar aqui que en CI.
        self.assertNotRegex(lock_text, re.compile(r">=|<=|~=|!=|\*|(?:^|\n)\s*-r"))


if __name__ == "__main__":
    unittest.main()
