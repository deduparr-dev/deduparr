import * as React from "react";

import { cn } from "@/lib/utils";

interface InputProps extends React.ComponentProps<"input"> {
  ref?: React.Ref<HTMLInputElement>;
}

const Input = ({ className, type, ref, onChange, ...props }: InputProps) => {
  return (
    <input
      type={type}
      className={cn(
        "flex h-10 w-full rounded-md border border-border bg-card px-3 py-2 text-base text-foreground file:border-0 file:bg-transparent file:text-sm file:font-medium file:text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:border-muted-foreground disabled:cursor-not-allowed disabled:opacity-50 md:text-sm",
        className
      )}
      ref={ref}
      // The browser hides the spaces around an address, but hands them to React
      onChange={
        type === "url"
          ? (e) => {
              e.target.value = e.target.value.trim();
              onChange?.(e);
            }
          : onChange
      }
      {...props}
    />
  );
};
Input.displayName = "Input";

export { Input };
