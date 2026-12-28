import { FieldValues, Path, UseFormReturn } from "react-hook-form";
import { FieldErrorsResponse } from "@/schemas/shared";

// Shows the errors of a failed response under the form fields they concern, and
// moves the cursor to the first, which scrolls it into view.
// Returns true when every error has its field in the form; otherwise the caller
// must show the error's text too. Each of the form's values needs an input, or
// an error on it counts as shown while nothing displays it.
export function showFieldErrors<T extends FieldValues>(
  form: Pick<UseFormReturn<T>, "getValues" | "setError">,
  errorBody: unknown,
): boolean {
  const fieldErrors = FieldErrorsResponse.safeParse(errorBody);
  if (!fieldErrors.success) return false;

  const formValues = form.getValues();
  let everyErrorShown = true;
  let anyErrorShown = false;

  for (const { loc, msg } of fieldErrors.data.detail) {
    const field = String(loc[1]);

    if (Object.hasOwn(formValues, field)) {
      form.setError(
        field as Path<T>,
        { type: "server", message: msg },
        { shouldFocus: !anyErrorShown },
      );
      anyErrorShown = true;
    } else {
      everyErrorShown = false;
    }
  }

  return everyErrorShown;
}
