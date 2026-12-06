import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "JobSync",
  description: "Reverse ATS",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className="dark">
      <body className="bg-[#031427] m-0 p-0">{children}</body>
    </html>
  );
}
