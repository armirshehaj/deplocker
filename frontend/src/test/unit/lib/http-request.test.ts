import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import HttpRequest from "@/lib/api/http-request";

const mockFetch = vi.fn<typeof fetch>();

function sendAndFailWith(status: number, body: object) {
  mockFetch.mockResolvedValue(Response.json(body, { status }));
  return new HttpRequest(`${API_URL}/auth/register`, { body: {} }).send();
}

describe("HttpRequest, on a failed response", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", mockFetch);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("joins a list of field errors into text, without the validators' prefix", async () => {
    const [data, error] = await sendAndFailWith(422, {
      detail: [
        {
          type: "value_error",
          loc: ["body", "domain"],
          msg: "Value error, Domain must be a full hostname",
          input: "shop",
        },
        {
          type: "missing",
          loc: ["body", "port"],
          msg: "Field required",
          input: {},
        },
      ],
    });

    expect(data).toBeNull();
    expect(error).toBe("Domain must be a full hostname; Field required");
  });

  it("keeps a text detail as it is", async () => {
    const [data, error] = await sendAndFailWith(403, {
      detail: "Only owners may do this.",
    });

    expect(data).toBeNull();
    expect(error).toBe("Only owners may do this.");
  });

  it("returns the raw body as the third element", async () => {
    const body = {
      detail: [
        {
          type: "value_error",
          loc: ["body", "domain"],
          msg: "Value error, Domain must be a full hostname",
          input: "shop",
        },
      ],
    };

    const [, , errorBody] = await sendAndFailWith(422, body);

    expect(errorBody).toEqual(body);
  });
});
