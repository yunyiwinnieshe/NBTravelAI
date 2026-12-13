import { defineRailway, github, project, service, volume } from "railway/iac";

export default defineRailway(() => {
  const data = volume("waypoint-data", { sizeMB: 500 });
  const demo = service("waypoint-demo", {
    source: github("yunyiwinnieshe/NBTravelAI", { branch: "main" }),
    build: { builder: "DOCKERFILE" },
    healthcheck: "/health",
    healthcheckTimeout: 90,
    replicas: 1,
    volumeMounts: { "/data": data },
    env: {
      PORT: "8000",
      RAILWAY_RUN_UID: "0",
      ENABLE_LOCAL_AI_DASHBOARD: "0",
      FLIGHT_PROVIDER: "duffel",
      ORIGIN_RESOLUTION_PROVIDER: "duffel",
      ORIGIN_LOCATION_DB_PATH: "/data/locations.sqlite3",
      PLANNING_SESSION_DB_PATH: "/data/planning-sessions.sqlite3",
      PROVIDER_BUDGET_DB_PATH: "/data/provider-budget.sqlite3",
      EXTRACTION_PROVIDER: "deepseek",
      DEEPSEEK_MODEL: "deepseek-flash",
      DEMO_REQUESTS_PER_MINUTE: "12",
      DEMO_TRUST_RAILWAY_EDGE: "1",
      DUFFEL_DAILY_CALL_LIMIT: "250",
      DEEPSEEK_DAILY_BUDGET_USD: "10.00",
    },
  });

  return project("waypoint-demo", {
    resources: [demo, data],
    variables: {
      ignore: ["waypoint-demo/DUFFEL_ACCESS_TOKEN", "waypoint-demo/DEEPSEEK_API_KEY"],
    },
  });
});
