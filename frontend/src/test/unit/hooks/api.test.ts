import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import * as z from "zod";
import useAPIOnMount from "@/lib/hooks/api";

const mockToastError = vi.hoisted(() => vi.fn());

vi.mock("react-toastify", () => ({
  toast: { error: mockToastError },
}));

const mockFetch = vi.fn<typeof fetch>();

const firstURL = `${API_URL}/projects?org_id=first`;
const secondURL = `${API_URL}/projects?org_id=second`;

function renderAPIHook() {
  return renderHook(({ url }) => useAPIOnMount(url, z.array(z.string())), {
    initialProps: { url: firstURL },
  });
}

// Leaves the next request unanswered until the returned function is called
function holdNextAnswer() {
  let release!: (response: Response) => void;
  mockFetch.mockReturnValueOnce(
    new Promise((resolve) => {
      release = resolve;
    }),
  );
  return (response: Response) =>
    act(async () => {
      release(response);
      // Until the hook has handled the answer
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
}

const refusal = () => Response.json({ detail: "Not allowed" }, { status: 403 });

describe("useAPIOnMount", () => {
  beforeEach(() => {
    mockFetch.mockReset();
    mockToastError.mockReset();
    vi.stubGlobal("fetch", mockFetch);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("fetches again on reload, and a successful answer clears the error", async () => {
    mockFetch
      .mockResolvedValueOnce(refusal())
      .mockResolvedValueOnce(Response.json(["Shop"]));
    const { result } = renderAPIHook();
    await waitFor(() => expect(result.current[1]).toBe("Not allowed"));

    act(() => result.current[2]());

    await waitFor(() => expect(result.current[0]).toEqual(["Shop"]));
    expect(result.current[1]).toBeNull();
    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  it("fetches again when the URL changes, and only then", async () => {
    mockFetch
      .mockResolvedValueOnce(Response.json(["Shop"]))
      .mockResolvedValueOnce(Response.json(["Blog"]));
    const { result, rerender } = renderAPIHook();
    await waitFor(() => expect(result.current[0]).toEqual(["Shop"]));

    rerender({ url: firstURL });
    expect(mockFetch).toHaveBeenCalledTimes(1);

    rerender({ url: secondURL });

    await waitFor(() => expect(result.current[0]).toEqual(["Blog"]));
    expect(mockFetch.mock.calls.map(([url]) => url)).toEqual([
      firstURL,
      secondURL,
    ]);
  });

  it("ignores a late answer for the former URL", async () => {
    const answerFirst = holdNextAnswer();
    mockFetch.mockResolvedValueOnce(Response.json(["Blog"]));
    const { result, rerender } = renderAPIHook();

    rerender({ url: secondURL });
    await waitFor(() => expect(result.current[0]).toEqual(["Blog"]));

    await answerFirst(Response.json(["Shop"]));
    expect(result.current[0]).toEqual(["Blog"]);
  });

  it("ignores an answer that arrives after unmounting", async () => {
    const answerFirst = holdNextAnswer();
    const { unmount } = renderAPIHook();

    unmount();
    await answerFirst(refusal());

    expect(mockToastError).not.toHaveBeenCalled();
  });
});
