import { describe, it, expect } from "vitest";
import { renderHook } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { showFieldErrors } from "@/lib/utils/form-errors";

function renderForm() {
  const { result } = renderHook(() =>
    useForm({ defaultValues: { name: "", domain: "" } }),
  );
  return result.current;
}

const nameTaken = {
  type: "taken",
  loc: ["body", "name"],
  msg: "This name is already taken.",
};

describe("showFieldErrors", () => {
  it("shows each error under its field", () => {
    const form = renderForm();

    const everyErrorShown = showFieldErrors(form, {
      detail: [
        nameTaken,
        {
          type: "value_error",
          loc: ["body", "domain"],
          msg: "Value error, Domain must be a full hostname",
          input: "shop",
        },
      ],
    });

    expect(everyErrorShown).toBe(true);
    expect(form.getFieldState("name").error?.message).toBe(
      "This name is already taken.",
    );
    expect(form.getFieldState("domain").error?.message).toBe(
      "Domain must be a full hostname",
    );
  });

  it("returns false when the form lacks a field, and still shows the others", () => {
    const form = renderForm();

    const everyErrorShown = showFieldErrors(form, {
      detail: [
        {
          type: "missing",
          loc: ["body", "organization_id"],
          msg: "Field required",
          input: {},
        },
        nameTaken,
      ],
    });

    expect(everyErrorShown).toBe(false);
    expect(form.getFieldState("name").error?.message).toBe(
      "This name is already taken.",
    );
  });

  it("returns false for an error about the request as a whole", () => {
    const form = renderForm();

    expect(
      showFieldErrors(form, {
        detail: [{ type: "missing", loc: ["body"], msg: "Field required" }],
      }),
    ).toBe(false);
  });

  it("returns false for a text detail", () => {
    const form = renderForm();

    expect(showFieldErrors(form, { detail: "Project not found" })).toBe(false);
    expect(form.getFieldState("name").error).toBeUndefined();
  });
});
