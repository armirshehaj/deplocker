import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { networkErrorToasterMessage } from "@/globals";
import {
  creationRequests,
  expectDialogToAwait,
  expectDialogToKeep,
  expectErrorUnder,
  holdAnswer,
  mockFetch,
  openDashboard,
  organization,
  sentBody,
  shop,
  stubAPI,
  submitDialog,
} from "./helpers";

const blog = {
  ...shop,
  id: "c3a7f0de-2b64-4a0e-9d1b-7e8f9a0b1c03",
  name: "Blog",
  slug: "blog",
  description: "News about the store",
};

const blogEntries = { Name: "Blog", Description: "News about the store" };

let projects: object[];
let answerList: () => Response;
let answerCreation: () => Response | Promise<Response>;

function submitNewProject(entries: Record<string, string>) {
  return submitDialog("Create project", entries);
}

describe("Dashboard", () => {
  beforeEach(() => {
    projects = [shop];
    answerList = () => Response.json(projects);
    stubAPI({
      [`GET /projects?org_id=${organization.id}`]: () => answerList(),
      "POST /projects": () => answerCreation(),
      [`GET /deployments?org_id=${organization.id}`]: () => Response.json([]),
    });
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
    await submitNewProject(blogEntries);

    expect(await screen.findByText("News about the store")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      await screen.findByText("Project 'Blog' was created."),
    ).toBeInTheDocument();

    expect(sentBody()).toEqual({
      organization_id: organization.id,
      name: "Blog",
      description: "News about the store",
    });
  });

  it("asks for a name before calling the API, and for no description", async () => {
    openDashboard("/dashboard/projects");
    await submitNewProject({ Name: "", Description: "" });

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Give the project a name.",
    );
    expect(creationRequests()).toHaveLength(0);
  });

  it("shows a taken name under Name and keeps the entries", async () => {
    const entries = { Name: "Shop", Description: "A second store" };
    const nameTaken = "The name 'Shop' is already taken in this organization!";
    answerCreation = () =>
      Response.json(
        { detail: [{ type: "taken", loc: ["body", "name"], msg: nameTaken }] },
        { status: 409 },
      );
    openDashboard("/dashboard/projects");
    await submitNewProject(entries);

    await expectErrorUnder("Name", nameTaken);
    expectDialogToKeep(entries);
  });

  it("shows a refusal as a toast and keeps the entries", async () => {
    const refusal = "This action requires the admin role.";
    answerCreation = () => Response.json({ detail: refusal }, { status: 403 });
    openDashboard("/dashboard/projects");
    await submitNewProject(blogEntries);

    const toast = await screen.findByText(refusal);
    expect(screen.getByRole("dialog")).not.toContainElement(toast);
    expectDialogToKeep(blogEntries);
  });

  it("shows a network failure once", async () => {
    answerCreation = () => Promise.reject(new TypeError("Failed to fetch"));
    openDashboard("/dashboard/projects");
    await submitNewProject(blogEntries);

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Create" })).toBeEnabled(),
    );
    expect(await screen.findAllByText(networkErrorToasterMessage)).toHaveLength(
      1,
    );
  });

  it("keeps the dialog open, with Create disabled, until the API answers", async () => {
    const { answer, release } = holdAnswer();
    answerCreation = () => answer;
    openDashboard("/dashboard/projects");
    await submitNewProject(blogEntries);

    await expectDialogToAwait(release, blogEntries);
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
