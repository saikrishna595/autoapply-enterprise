import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = { title: "Autoapply Workspace", description: "Your job application workspace" };

export default function Layout({ children }: Readonly<{ children: React.ReactNode }>) {
  return <html lang="en"><body>{children}</body></html>;
}
