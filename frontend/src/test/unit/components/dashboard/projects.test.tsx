import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ToastContainer } from "react-toastify";
import App from "@/App";
import { networkErrorToasterMessage } from "@/globals";

const organization = {
  id: "0b8f6a52-3f0e-4d53-9a0c-6f2f5f5b7c01",
  name: "Acme",
  slug: "acme",
};

const shop = {
  id: "5d1c1c0e-8a55-4c58-8f0b-0d1f6f0a1b02",
  organization_id: organization.id,
  name: "Shop",
  slug: "shop",
  description: "The online store",
  status: "created",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const blog = {
  ...shop,
  id: "c3a7f0de-2b64-4a0e-9d1b-7e8f9a0b1c03",
  name: "Blog",
  slug: "blog",
  description: "News about the store",
};

const mockFetch = vi.fn<typeof fetch>();

let projects: object[];
let answerList: () => Response;
let answerCreation: () => Response | Promise<Response>;

function answer(url: string, method?: string): Response | Promise<Response> {
  if (url === `${API_URL}/auth/session/check`) {
    return Response.json({
      user_id: 1,
      email: "john@example.com",
      role: "user",
      created_at: "2026-01-01T00:00:00Z",
    });
  }
  if (url === `${API_URL}/orgs`) return Response.json([organization]);
  if (url === `${API_URL}/projects?org_id=${organization.id}`) {
    return answerList();
  }
  if (url === `${API_URL}/projects` && method === "POST") {
    return answerCreation();
  }
  throw new Error(`No answer prepared for ${method} ${url}`);
}

function openDashboard(path: string) {
  window.history.pushState({}, "", path);
  render(
    <>
      <App />
      <ToastContainer />
    </>,
  );
}

async function submitNewProject(name: string, description: string) {
  fireEvent.click(
    await screen.findByRole("button", { name: "Create project" }),
  );

  const dialog = within(await screen.findByRole("dialog"));
  fireEvent.change(dialog.getByLabelText("Name"), { target: { value: name } });
  fireEvent.change(dialog.getByLabelText("Description"), {
    target: { value: description },
  });
  fireEvent.click(dialog.getByRole("button", { name: "Create" }));
}

function creationRequests() {
  return mockFetch.mock.calls.filter(([, init]) => init?.method === "POST");
}

function expectDialogToKeep(name: string, description: string) {
  const dialog = within(screen.getByRole("dialog"));
  expect(dialog.getByLabelText("Name")).toHaveValue(name);
  expect(dialog.getByLabelText("Description")).toHaveValue(description);
}

describe("Dashboard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    projects = [shop];
    answerList = () => Response.json(projects);
    mockFetch.mockImplementation(async (url, init) =>
      answer(String(url), init?.method),
    );
    vi.stubGlobal("fetch", mockFetch);
    vi.stubGlobal("matchMedia", () => ({
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("lists the organization's projects", async () => {
    openDashboard("/dashboard/projects");

    expect(await screen.findByText("Shop")).toBeInTheDocument();
    expect(screen.getByText("The online store")).toBeInTheDocument();
  });

  it("says on the page why the projects could not be listed", async () => {
    const failure = "The projects are unavailable.";
    answerList = () => Response.json({ detail: failure }, { status: 503 });
    openDashboard("/dashboard/projects");

    const page = within(await screen.findByRole("main"));
    expect(await page.findByText(failure)).toBeInTheDocument();
  });

  it("creates a project and shows it in the list", async () => {
    answerCreation = () => {
      projects = [shop, blog];
      return Response.json(blog, { status: 201 });
    };
    openDashboard("/dashboard/projects");
    await submitNewProject("Blog", "News about the store");

    expect(await screen.findByText("News about the store")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      await screen.findByText("Project 'Blog' was created."),
    ).toBeInTheDocument();

    const [[, init]] = creationRequests();
    expect(JSON.parse(String(init?.body))).toEqual({
      organization_id: organization.id,
      name: "Blog",
      description: "News about the store",
    });
  });

  it("asks for a name before calling the API, and for no description", async () => {
    openDashboard("/dashboard/projects");
    await submitNewProject("", "");

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Give the project a name.",
    );
    expect(creationRequests()).toHaveLength(0);
  });

  it("shows a taken name under Name and keeps the entries", async () => {
    const nameTaken = "The name 'Shop' is already taken in this organization!";
    answerCreation = () =>
      Response.json(
        { detail: [{ type: "taken", loc: ["body", "name"], msg: nameTaken }] },
        { status: 409 },
      );
    openDashboard("/dashboard/projects");
    await submitNewProject("Shop", "A second store");

    const name = await screen.findByLabelText("Name");
    await waitFor(() => expect(name).toBeInvalid());
    expect(
      within(name.closest<HTMLElement>("[data-slot=field]")!).getByRole(
        "alert",
      ),
    ).toHaveTextContent(nameTaken);
    // Shown under the field alone, not as a toast too
    expect(screen.getAllByText(nameTaken)).toHaveLength(1);
    expectDialogToKeep("Shop", "A second store");
  });

  it("shows a refusal as a toast and keeps the entries", async () => {
    const refusal = "This action requires the admin role.";
    answerCreation = () => Response.json({ detail: refusal }, { status: 403 });
    openDashboard("/dashboard/projects");
    await submitNewProject("Blog", "News about the store");

    const toast = await screen.findByText(refusal);
    expect(screen.getByRole("dialog")).not.toContainElement(toast);
    expectDialogToKeep("Blog", "News about the store");
  });

  it("shows a network failure once", async () => {
    answerCreation = () => Promise.reject(new TypeError("Failed to fetch"));
    openDashboard("/dashboard/projects");
    await submitNewProject("Blog", "News about the store");

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Create" })).toBeEnabled(),
    );
    expect(await screen.findAllByText(networkErrorToasterMessage)).toHaveLength(
      1,
    );
  });

  it("keeps the dialog open, with Create disabled, until the API answers", async () => {
    let release!: (response: Response) => void;
    answerCreation = () =>
      new Promise((resolve) => {
        release = resolve;
      });
    openDashboard("/dashboard/projects");
    await submitNewProject("Blog", "News about the store");

    const create = screen.getByRole("button", { name: "Create" });
    await waitFor(() => expect(create).toBeDisabled());
    fireEvent.keyDown(create, { key: "Escape" });
    expectDialogToKeep("Blog", "News about the store");

    await waitFor(() => expect(creationRequests()).toHaveLength(1));
    release(Response.json({ detail: "Not allowed" }, { status: 403 }));
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.keyDown(create, { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("leads from one section to another without asking for the organizations again", async () => {
    openDashboard("/dashboard/projects");
    await screen.findByText("Shop");

    fireEvent.click(screen.getByRole("button", { name: "Deployments" }));

    expect(
      await screen.findByRole("heading", { name: "Deployments" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Shop")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "deployments" })).toHaveAttribute(
      "href",
      "/dashboard/deployments",
    );
    expect(screen.getByRole("button", { name: "Deployments" })).toHaveAttribute(
      "data-active",
      "true",
    );
    expect(screen.getByRole("button", { name: "Projects" })).toHaveAttribute(
      "data-active",
      "false",
    );
    expect(
      mockFetch.mock.calls.filter(([url]) => url === `${API_URL}/orgs`),
    ).toHaveLength(1);
  });

  it("shows the error page for an unknown path", async () => {
    openDashboard("/dashboard/unknown");

    expect(await screen.findByText("404")).toBeInTheDocument();
  });
});
