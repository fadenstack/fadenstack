/**
 * Files dropped on the chat or pasted into its message box, for the list the paper clip fills.
 *
 * The whole page takes a drop: beside the message box, the browser would open the file and leave the chat.
 */
import { useEffect, useState } from "react";

/** Without a "still here" from the browser for this long, the files were dragged away. It sends one at least every 350 ms. */
const GONE_MS = 700;

/** The files in a drop or a paste. Not folders: one comes as a file that cannot be read. */
function filesIn(data: DataTransfer): File[] {
  return [...data.items]
    .filter((item) => item.kind === "file" && !item.webkitGetAsEntry?.()?.isDirectory)
    .map((item) => item.getAsFile())
    .filter((file): file is File => file !== null);
}

/**
 * The files a paste is about. Cells from Excel or a passage from Word bring a picture of themselves along: with text
 * in the paste, the text is meant. macOS adds the names of copied files as text: those are still files.
 */
export function pastedFiles(data: DataTransfer): File[] {
  const files = filesIn(data);
  const lines = data.getData("text/plain").split(/[\r\n]+/).filter(Boolean);
  return lines.every((line) => files.some((file) => file.name === line)) ? files : [];
}

/**
 * Hands *onFiles* the files dropped anywhere on the page, and says whether files are over it now. While *enabled* is
 * false, or over an open dialog, a drop does nothing. What another part of the page takes is left to it.
 */
export function useFileDrop(onFiles: (files: File[]) => void, enabled: boolean): boolean {
  const [over, setOver] = useState(false);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const leave = () => {
      clearTimeout(timer);
      setOver(false);
    };
    /** Whether *event* brings files that nobody else takes; the browser then leaves them alone. */
    const brings = (event: DragEvent): boolean => {
      if (event.defaultPrevented || !event.dataTransfer?.types.includes("Files")) return false;
      event.preventDefault();
      return true;
    };
    const takes = (event: DragEvent) =>
      enabled && !(event.target instanceof Element && event.target.closest(".MuiModal-root"));

    const onDrag = (event: DragEvent) => {
      if (!brings(event)) return;
      const taken = takes(event);
      event.dataTransfer!.dropEffect = taken ? "copy" : "none";
      clearTimeout(timer);
      setOver(taken);
      timer = setTimeout(leave, GONE_MS);
    };
    const onDrop = (event: DragEvent) => {
      leave();
      if (!brings(event) || !takes(event)) return;
      const files = filesIn(event.dataTransfer!);
      if (files.length > 0) onFiles(files);
    };

    window.addEventListener("dragenter", onDrag);
    window.addEventListener("dragover", onDrag);
    window.addEventListener("drop", onDrop);
    return () => {
      leave();
      window.removeEventListener("dragenter", onDrag);
      window.removeEventListener("dragover", onDrag);
      window.removeEventListener("drop", onDrop);
    };
  }, [onFiles, enabled]);

  return over;
}
