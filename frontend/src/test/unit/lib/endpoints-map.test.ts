import { describe, it, expect } from "vitest";
import { resolveEndpointConfig } from "@/lib/api/endpoints-map";

describe("resolveEndpointConfig", () => {
  it.each([
    ["/applications/42", "GET"],
    ["/applications/42/deploy", "POST"],
    ["/applications?project_id=42", "GET"],
    ["/deployments?org_id=42", "GET"],
    ["/deployments/42", "GET"],
  ])("finds the method of %s", (path, method) => {
    expect(resolveEndpointConfig(`${API_URL}${path}`).method).toBe(method);
  });

  it.each(["/applications/42/unknown", "/unknown/applications/42"])(
    "refuses %s, which only holds a known address",
    (path) => {
      expect(() => resolveEndpointConfig(`${API_URL}${path}`)).toThrow(
        "Configuration not found",
      );
    },
  );
});
