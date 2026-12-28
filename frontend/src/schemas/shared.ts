import * as z from "zod";

export const SuccessReponse = z.object({
  message: z.string().min(1),
});

// The body of a failed response that says which field of the request each error
// concerns: `loc` leads to the field, as in ["body", "name"]
export const FieldErrorsResponse = z.object({
  detail: z
    .array(
      z.object({
        loc: z.array(z.union([z.string(), z.number()])),
        // The API prefixes the messages of the platform's own validators
        msg: z.string().transform((msg) => msg.replace(/^Value error, /, "")),
      }),
    )
    .min(1),
});
