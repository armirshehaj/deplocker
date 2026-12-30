import { Link, Outlet, useMatch } from "react-router-dom";
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbList,
} from "../shadcn/breadcrumb";
import { Card } from "../shadcn/card";
import AppSidebar from "./sections/AppSidebar";
import { SidebarProvider, SidebarTrigger } from "../shadcn/sidebar";
import useAPIOnMount from "@/lib/hooks/api";
import { OrganizationSummaries } from "@/schemas/organizations";

// The frame every dashboard page is drawn in. Pages read the organization they
// show from the outlet's context.
export default function Dashboard() {
  const [organizations] = useAPIOnMount(
    `${API_URL}/orgs`,
    OrganizationSummaries,
  );
  const organization = organizations?.[0];
  const section = useMatch("/dashboard/:section/*")?.params.section;

  return (
    <SidebarProvider>
      <AppSidebar organizations={organizations ?? []} />

      <main className="flex flex-col w-full min-w-0 pr-2">
        <header className="flex items-center gap-2 p-2">
          <SidebarTrigger className="cursor-pointer" />
          <div className="shrink-0 bg-border w-px mr-2 h-4"></div>
          <Breadcrumb className="m-2 p-2">
            <BreadcrumbList>
              <BreadcrumbItem>
                <Link to={`/dashboard/${section}`} className="capitalize">
                  {section}
                </Link>
              </BreadcrumbItem>
            </BreadcrumbList>
          </Breadcrumb>
        </header>
        <div className="border text-card-foreground shadow-sm rounded-xl">
          <Card className="rounded-xl bg-background shadow-md m-1.5">
            {organization && <Outlet context={organization} />}
          </Card>
        </div>
      </main>
    </SidebarProvider>
  );
}
