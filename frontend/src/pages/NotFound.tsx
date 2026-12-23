import { useLocation } from "react-router-dom";

const NotFound = () => {
  const location = useLocation();

  // Log 404 error directly (no useEffect needed)
  console.error("404 Error: User attempted to access non-existent route:", location.pathname);

  return (
    <div className="flex min-h-screen items-center justify-center">
      <div className="text-center">
        <h1 className="mb-4 text-4xl font-bold">404</h1>
        <p className="mb-4 text-xl text-muted-foreground">Oops! Page not found</p>
        <a href="/" className="text-blue-500 underline hover:text-blue-400">
          Return to Home
        </a>
      </div>
    </div>
  );
};

export default NotFound;
