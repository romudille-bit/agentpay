import { defineRailway, github, project, service } from "railway/iac";

export default defineRailway(() => {
  const agentpay = github("romudille-bit/agentpay", { branch: "main", checkSuites: false });

  const gatewayTestnet = service("gateway-testnet", {
    source: github("romudille-bit/agentpay", { branch: "main" }),
    build: { buildEnvironment: "V3", builder: "NIXPACKS" },
    start: "sh -c 'uvicorn gateway.main:app --host 0.0.0.0 --port $PORT'",
    healthcheck: "/health",
    healthcheckTimeout: 120,
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 3 },
    replicas: { "europe-west4-drams3a": 1 },
  });
  const duneTool = service("dune-tool", {
    // Offline service. Settings from tools/railway.toml, not the gateway's.
    build: { builder: "NIXPACKS" },
    start: "uvicorn dune_tool:app --host 0.0.0.0 --port $PORT",
    healthcheck: "/health",
    healthcheckTimeout: 30,
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 3 },
    replicas: { "asia-southeast1-eqsg3a": 1 },
  });
  const gateway = service("gateway", {
    source: agentpay,
    build: { buildEnvironment: "V3", builder: "NIXPACKS" },
    start: "sh -c 'uvicorn gateway.main:app --host 0.0.0.0 --port $PORT'",
    healthcheck: "/health",
    healthcheckTimeout: 120,
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 3 },
    replicas: { "europe-west4-drams3a": 1 },
    domains: ["agentpay.tools"],
  });
  const prober = service("prober", {
    source: agentpay,
    build: { buildEnvironment: "V3", builder: "NIXPACKS", watchPatterns: ["agents/prober/**", "gateway/radar*.py", "agentpay/**", "requirements.txt", ".python-version"] },
    start: "python agents/prober/run.py",
    deploy: { cronSchedule: "0 5 * * 1,4", restartPolicyType: "NEVER" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
  });
  const analyst = service("analyst", {
    source: github("romudille-bit/agentpay", { branch: "main", checkSuites: false, rootDirectory: "agents/analyst" }),
    build: { buildEnvironment: "V3", builder: "NIXPACKS" },
    start: "python run.py",
    deploy: { cronSchedule: "0 13 * * *", restartPolicyType: "NEVER" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
  });
  const mcp = service("mcp", {
    source: github("romudille-bit/agentpay", { branch: "main", checkSuites: false, rootDirectory: "/npm" }),
    // Railpack: Node version and start command come from npm/railpack.json.
    build: { buildEnvironment: "V3", builder: "RAILPACK" },
    healthcheck: "/health",
    healthcheckTimeout: 60,
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 3 },
    replicas: { "europe-west4-drams3a": 1 },
  });

  return project("agentpay", {
    variables: { managed: false },
    resources: [gatewayTestnet, duneTool, gateway, prober, analyst, mcp],
  });
});
