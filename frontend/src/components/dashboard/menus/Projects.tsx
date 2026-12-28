import { Button } from "@/components/shadcn/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/shadcn/dialog";
import {
  Field,
  FieldError,
  FieldGroup,
  FieldLabel,
} from "@/components/shadcn/field";
import { Input } from "@/components/shadcn/input";
import HttpRequest from "@/lib/api/http-request";
import useAPIOnMount from "@/lib/hooks/api";
import { showFieldErrors } from "@/lib/utils/form-errors";
import { OrganizationSummary } from "@/schemas/organizations";
import { Project, ProjectCreateRequest, ProjectList } from "@/schemas/projects";
import { zodResolver } from "@hookform/resolvers/zod";
import { FolderInput, Loader2, Plus } from "lucide-react";
import { useState } from "react";
import { Controller, useForm } from "react-hook-form";
import { useOutletContext } from "react-router-dom";
import { toast } from "react-toastify";
import * as z from "zod";
import MainHeader from "../sections/MainHeader";

interface ProjectCreateFormProps {
  organizationId: string;
  onCreated: () => void;
}

function ProjectCreateForm({
  organizationId,
  onCreated,
}: ProjectCreateFormProps) {
  const [open, setOpen] = useState<boolean>(false);

  const form = useForm<z.infer<typeof ProjectCreateRequest>>({
    resolver: zodResolver(ProjectCreateRequest),
    defaultValues: {
      name: "",
      description: "",
    },
  });

  const onSubmit = async (data: z.infer<typeof ProjectCreateRequest>) => {
    const request = new HttpRequest(`${API_URL}/projects`, {
      body: { organization_id: organizationId, ...data },
    });
    const [project, error, errorBody] = await request.send(Project);

    if (project) {
      setOpen(false);
      form.reset();
      toast.success(`Project '${project.name}' was created.`);
      onCreated();
    }

    if (error && !showFieldErrors(form, errorBody)) {
      toast.error(error, { toastId: error });
    }
  };

  // The dialog shows why a project was refused, so it stays until the API answers
  const changeOpen = (open: boolean) => {
    if (!form.formState.isSubmitting) setOpen(open);
  };

  return (
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogTrigger asChild>
        <Button type="button" className="cursor-pointer">
          <Plus /> Create project
        </Button>
      </DialogTrigger>
      <DialogContent>
        <form
          onSubmit={form.handleSubmit(onSubmit)}
          className="flex flex-col gap-6"
        >
          <DialogHeader>
            <DialogTitle>Create a new project</DialogTitle>
            <DialogDescription>Launch a new project</DialogDescription>
          </DialogHeader>
          <FieldGroup>
            <Controller
              name="name"
              control={form.control}
              render={({ field, fieldState }) => (
                <Field>
                  <FieldLabel htmlFor="project-name">Name</FieldLabel>
                  <Input
                    {...field}
                    id="project-name"
                    type="text"
                    placeholder="Acme Corp"
                    aria-invalid={fieldState.invalid}
                  />
                  <FieldError errors={[fieldState.error]} />
                </Field>
              )}
            />
            <Controller
              name="description"
              control={form.control}
              render={({ field, fieldState }) => (
                <Field>
                  <FieldLabel htmlFor="project-description">
                    Description
                  </FieldLabel>
                  <Input
                    {...field}
                    id="project-description"
                    type="text"
                    placeholder="Description about your project (summary of its purpose)..."
                    aria-invalid={fieldState.invalid}
                  />
                  <FieldError errors={[fieldState.error]} />
                </Field>
              )}
            />
          </FieldGroup>
          <DialogFooter>
            <Button
              type="submit"
              className="cursor-pointer"
              disabled={form.formState.isSubmitting}
            >
              {form.formState.isSubmitting && (
                <Loader2 className="animate-spin" />
              )}
              Create
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export function Projects() {
  const organization = useOutletContext<z.infer<typeof OrganizationSummary>>();
  const [projects, error, reload] = useAPIOnMount(
    `${API_URL}/projects?org_id=${organization.id}`,
    ProjectList,
  );

  return (
    <>
      <MainHeader
        titleIcon={<FolderInput />}
        title="Projects"
        subtitle="Create and manage your projects"
        actionButton={
          <ProjectCreateForm
            organizationId={organization.id}
            onCreated={reload}
          />
        }
      />
      {error && <p className="px-6 text-sm text-destructive">{error}</p>}
      <ul className="px-6">
        {projects?.map((project) => (
          <li key={project.id} className="border-t py-4">
            <p className="font-medium">{project.name}</p>
            <p className="text-sm text-muted-foreground">
              {project.description}
            </p>
          </li>
        ))}
      </ul>
    </>
  );
}
