import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { SignupForm } from "@/components/auth/SignupForm";

const mockFetch = vi.fn<typeof fetch>();

describe("SignupForm", () => {
  beforeEach(() => {
    mockFetch.mockReset();
    mockFetch.mockImplementation(async () =>
      Response.json({ available: true }),
    );
    vi.stubGlobal("fetch", mockFetch);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([
    ["ann#1", "ann%231"],
    ["ann/b", "ann%2Fb"],
  ])("checks the username %s exactly as typed", async (username, encoded) => {
    render(<SignupForm />, { wrapper: MemoryRouter });
    fireEvent.change(screen.getByLabelText("Username"), {
      target: { value: username },
    });

    await waitFor(() =>
      expect(mockFetch).toHaveBeenCalledWith(
        `${API_URL}/auth/check-username?username=${encoded}`,
        expect.anything(),
      ),
    );
  });
});
