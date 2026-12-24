import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";

const mockSend = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api/http-request", () => ({
  default: class MockHttpRequest {
    send = mockSend;
  },
}));

import Login from "@/components/auth/Login";
import { AuthProvider } from "@/contexts/AuthContext";

function BackButton() {
  const navigate = useNavigate();
  return <button onClick={() => navigate(-1)}>Back</button>;
}

// Opens `path` from a page the browser's Back button should return to
function openFromHomePage(path: string) {
  render(
    <MemoryRouter initialEntries={["/home", path]} initialIndex={1}>
      <BackButton />
      <Routes>
        <Route path="/home" element={<p>Home page</p>} />
        <Route path="/login" element={<Login />} />
        <Route path="/dashboard/projects" element={<p>Projects page</p>} />
        <Route
          path="/protected"
          element={
            <AuthProvider>
              <p>Protected page</p>
            </AuthProvider>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Login", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("sends a signed-in user to the dashboard, and Back past the login page", async () => {
    mockSend.mockResolvedValue([{ email: "john@example.com" }, null]);
    openFromHomePage("/login");

    expect(await screen.findByText("Projects page")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("Home page")).toBeInTheDocument();
  });

  it.each(["/login", "/protected"])(
    "shows the form to a visitor who opens %s, and lets them go back",
    async (path) => {
      mockSend.mockResolvedValue([null, "There is no active session!"]);
      openFromHomePage(path);

      expect(
        await screen.findByRole("button", { name: "Login" }),
      ).toBeInTheDocument();
      // Until the session check has answered
      await vi.waitFor(() => expect(mockSend).toHaveBeenCalled());
      await new Promise((resolve) => setTimeout(resolve, 0));

      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(await screen.findByText("Home page")).toBeInTheDocument();
    },
  );
});
