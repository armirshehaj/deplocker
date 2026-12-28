import { Field, FieldError, FieldLabel } from "@/components/shadcn/field";
import { Input } from "@/components/shadcn/input";
import { useId } from "react";
import {
  Control,
  FieldPath,
  FieldValues,
  useController,
} from "react-hook-form";

interface InputFieldProps<Values extends FieldValues, Output> extends Pick<
  React.ComponentProps<"input">,
  "placeholder" | "inputMode"
> {
  control: Control<Values, unknown, Output>;
  name: FieldPath<Values>;
  label: string;
}

// A form's text input, with its label above it and its error below
export default function InputField<Values extends FieldValues, Output>({
  control,
  name,
  label,
  ...inputProps
}: InputFieldProps<Values, Output>) {
  const id = useId();
  const { field, fieldState } = useController({ control, name });

  return (
    <Field>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <Input
        {...inputProps}
        {...field}
        id={id}
        type="text"
        aria-invalid={fieldState.invalid}
      />
      <FieldError errors={[fieldState.error]} />
    </Field>
  );
}
