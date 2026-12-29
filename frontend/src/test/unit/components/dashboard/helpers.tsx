import { expect, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ToastContainer } from "react-toastify";
import App from "@/App";

export const organization = {
  id: "0b8f6a52-3f0e-4d53-9a0c-6f2f5f5b7c01",
  name: "Acme",
  slug: "acme",
};

export const shop = {
  id: "5d1c1c0e-8a55-4c58-8f0b-0d1f6f0a1b02",
  organization_id: organization.id,
  name: "Shop",
  slug: "shop",
  description: "The online store",
  status: "created",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

// An application as a list shows it, without its environment variables
export const storefront = {
  id: "9e2b7c14-6d0a-4f3e-8b5c-1a2b3c4d5e04",
  project_id: shop.id,
  name: "Storefront",
  slug: "storefront",
  description: "The pages customers see",
  git_url: "https://github.com/acme/storefront",
  branch: "main",
  dockerfile_path: "./Dockerfile",
  port: 8000,
  domain: "shop.example.com",
  status: "running",
};

export const mockFetch = vi.fn<typeof fetch>();

type Answers = Record<string, () => Response | Promise<Response>>;

// Stands in for the API, with a signed-in user of one organization. `prepared`
// holds the test's own answers by request, such as "POST /projects".
export function stubAPI(prepared: Answers) {
  const answers: Answers = {
    "GET /auth/session/check": () =>
      Response.json({
        user_id: 1,
        email: "john@example.com",
        role: "user",
        created_at: "2026-01-01T00:00:00Z",
      }),
    "GET /orgs": () => Response.json([organization]),
    ...prepared,
  };

  mockFetch.mockReset();
  mockFetch.mockImplementation(async (url, init) => {
    const request = `${init?.method} ${String(url).replace(API_URL, "")}`;
    if (!answers[request]) throw new Error(`No answer prepared for ${request}`);
    return answers[request]();
  });
  vi.stubGlobal("fetch", mockFetch);
  vi.stubGlobal("matchMedia", () => ({
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

export function openDashboard(path: string) {
  window.history.pushState({}, "", path);
  render(
    <>
      <App />
      <ToastContainer />
    </>,
  );
}

// Opens a create dialog with its button, types each entry into the input of
// that label and submits
export async function submitDialog(
  button: string,
  entries: Record<string, string>,
) {
  fireEvent.click(await screen.findByRole("button", { name: button }));

  const dialog = within(await screen.findByRole("dialog"));
  for (const [label, value] of Object.entries(entries)) {
    fireEvent.change(dialog.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(dialog.getByRole("button", { name: "Create" }));
}

export function creationRequests() {
  return mockFetch.mock.calls.filter(([, init]) => init?.method === "POST");
}

export function sentBody() {
  const [[, init]] = creationRequests();
  return JSON.parse(String(init?.body));
}

export function expectDialogToKeep(entries: Record<string, string>) {
  const dialog = within(screen.getByRole("dialog"));
  for (const [label, value] of Object.entries(entries)) {
    expect(dialog.getByLabelText(label)).toHaveValue(value);
  }
}

// An answer the API gives only once `release` is called
export function holdAnswer() {
  let release!: (response: Response) => void;
  const answer = new Promise<Response>((resolve) => {
    release = resolve;
  });
  return { answer, release };
}

// Expects the dialog to stay on Escape, with Create disabled, until `release`
// gives the API's answer
export async function expectDialogToAwait(
  release: (response: Response) => void,
  entries: Record<string, string>,
) {
  const create = screen.getByRole("button", { name: "Create" });
  await waitFor(() => expect(create).toBeDisabled());
  fireEvent.keyDown(create, { key: "Escape" });
  expectDialogToKeep(entries);

  await waitFor(() => expect(creationRequests()).toHaveLength(1));
  release(Response.json({ detail: "Not allowed" }, { status: 403 }));
  await waitFor(() => expect(create).toBeEnabled());
  fireEvent.keyDown(create, { key: "Escape" });
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
}

// Expects the error under the input of that label alone, not as a toast too
export async function expectErrorUnder(label: string, error: string) {
  const input = await screen.findByLabelText(label);
  await waitFor(() => expect(input).toBeInvalid());

  const field = within(input.closest<HTMLElement>("[data-slot=field]")!);
  expect(field.getByRole("alert")).toHaveTextContent(error);
  expect(screen.getAllByText(error)).toHaveLength(1);
}
