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
import { FieldGroup } from "@/components/shadcn/field";
import HttpRequest from "@/lib/api/http-request";
import useAPIOnMount from "@/lib/hooks/api";
import { showFieldErrors } from "@/lib/utils/form-errors";
import {
  Application,
  ApplicationCreateRequest,
  ApplicationList,
} from "@/schemas/applications";
import { Project } from "@/schemas/projects";
import { zodResolver } from "@hookform/resolvers/zod";
import { AppWindow, Loader2, Plus } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { Link, useParams } from "react-router-dom";
import { toast } from "react-toastify";
import * as z from "zod";
import InputField from "../sections/InputField";
import MainHeader from "../sections/MainHeader";

interface ApplicationCreateFormProps {
  projectId: string;
  onCreated: () => void;
}

function ApplicationCreateForm({
  projectId,
  onCreated,
}: ApplicationCreateFormProps) {
  const [open, setOpen] = useState<boolean>(false);

  const form = useForm<
    z.input<typeof ApplicationCreateRequest>,
    unknown,
    z.output<typeof ApplicationCreateRequest>
  >({
    resolver: zodResolver(ApplicationCreateRequest),
    defaultValues: {
      name: "",
      description: "",
      git_url: "",
      branch: "main",
      dockerfile_path: "./Dockerfile",
      port: "8000",
      domain: "",
    },
  });

  const onSubmit = async (data: z.output<typeof ApplicationCreateRequest>) => {
    const request = new HttpRequest(`${API_URL}/applications`, {
      body: { project_id: projectId, env_vars: {}, ...data },
    });
    const [application, error, errorBody] = await request.send(Application);

    if (application) {
      setOpen(false);
      form.reset();
      toast.success(`Application '${application.name}' was created.`);
      onCreated();
    }

    if (error && !showFieldErrors(form, errorBody)) {
      toast.error(error, { toastId: error });
    }
  };

  // The dialog shows why an application was refused, so it stays until the API
  // answers
  const changeOpen = (open: boolean) => {
    if (!form.formState.isSubmitting) setOpen(open);
  };

  return (
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogTrigger asChild>
        <Button type="button" className="cursor-pointer">
          <Plus /> Create application
        </Button>
      </DialogTrigger>
      <DialogContent className="flex max-h-[calc(100%-2rem)] flex-col">
        <form
          onSubmit={form.handleSubmit(onSubmit)}
          className="flex min-h-0 flex-col gap-6"
        >
          <DialogHeader>
            <DialogTitle>Create a new application</DialogTitle>
            <DialogDescription>
              Built from the Dockerfile in its Git repository
            </DialogDescription>
          </DialogHeader>
          {/* In a small window the fields scroll, between the title and Create */}
          <FieldGroup className="-mx-6 w-auto overflow-y-auto px-6 pb-1">
            <InputField
              control={form.control}
              name="name"
              label="Name"
              placeholder="Storefront"
            />
            <InputField
              control={form.control}
              name="description"
              label="Description"
              placeholder="What the application does"
            />
            <InputField
              control={form.control}
              name="git_url"
              label="Repository URL"
              placeholder="https://github.com/acme/storefront"
            />
            <InputField control={form.control} name="branch" label="Branch" />
            <InputField
              control={form.control}
              name="dockerfile_path"
              label="Dockerfile path"
            />
            <InputField
              control={form.control}
              name="port"
              label="Port"
              inputMode="numeric"
            />
            <InputField
              control={form.control}
              name="domain"
              label="Domain"
              placeholder="shop.example.com"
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

function ProjectApplications({ projectId }: { projectId: string }) {
  // The id comes from the browser's address, where a link can put any text.
  // Encoded, it cannot lead to another address of the API.
  const [project, projectError] = useAPIOnMount(
    `${API_URL}/projects/${encodeURIComponent(projectId)}`,
    Project,
  );
  const [applications, applicationsError, reload] = useAPIOnMount(
    `${API_URL}/applications?project_id=${encodeURIComponent(projectId)}`,
    ApplicationList,
  );

  if (projectError) {
    return <p className="p-6 text-sm text-destructive">{projectError}</p>;
  }
  if (!project) return null;

  return (
    <>
      <MainHeader
        titleIcon={<AppWindow />}
        title={project.name}
        subtitle="Create and manage the project's applications"
        actionButton={
          <ApplicationCreateForm projectId={projectId} onCreated={reload} />
        }
      />
      {applicationsError && (
        <p className="px-6 text-sm text-destructive">{applicationsError}</p>
      )}
      <ul className="px-6">
        {applications?.map((application) => (
          <li key={application.id} className="border-t py-4">
            <Link
              to={`/dashboard/projects/${encodeURIComponent(projectId)}/applications/${application.id}`}
              className="font-medium hover:underline"
            >
              {application.name}
            </Link>
            <p className="text-sm text-muted-foreground">
              {application.description}
            </p>
            <p className="text-sm text-muted-foreground">
              {application.domain}
            </p>
            <p className="text-sm text-muted-foreground">
              {application.status}
            </p>
          </li>
        ))}
      </ul>
    </>
  );
}

export function Applications() {
  const { projectId = "" } = useParams();

  // The key gives each project a page of its own, which never shows another's
  // data
  return <ProjectApplications key={projectId} projectId={projectId} />;
}
