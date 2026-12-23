# Chat

Talk to your organisation's models: start a chat, pick a model, and find your chats again.

![The chat: your chats and projects on the left, suggestions in the middle, the message box at the bottom](../images/use/chat.png)

## Start a chat

![The message box: the text on top; under it the wrench, the puzzle piece and the paper clip on the left, the model, the thinking level and the send button on the right](../images/use/chat-composer.png)

1. Select **New chat** in the sidebar.
2. Pick a model in the **Model** picker.
3. Type your message and press Enter. Shift+Enter starts a new line.

The reply appears as it is written. To add a file, select the paper clip before you send, drag the file onto the chat, or paste it into the message box. A picture you attach shows in the message you sent.

??? info "More about starting a chat"
    A model is already picked: the first in the list, or the one you picked last. A new chat is named after the start of your first message. The model reads an attached file along with your question, and can use it for the rest of the chat. What files you can add, and the limits, are on [Knowledge](knowledge.md).

## Choose a model

![The Model picker opened, listing the models to choose from](../images/use/chat-model.png)

You can switch models in the middle of a chat: the next reply comes from the model now picked, and it sees the conversation so far.

The message box has the text on its own row. Below it, tools, skills and the paper clip are on the left; the model, the thinking level and the send button are on the right.

The thinking level is **Auto**, **Off**, **Low**, **Medium** or **High**. **Auto** lets the model decide. The menu shows only the levels the chosen model tells apart; for some models only **Off** makes a difference. **Off** answers faster; higher levels think longer before answering. The choice is kept per person and per model, and applies from your next message.

??? info "Where does a model run?"
    Some models run on your organisation's own machines, others at an outside provider. The name in the list does not always say which; ask your administrator if it matters for what you write. See [Your data and privacy](privacy.md).

## While a reply is written

| To | Do this |
|---|---|
| Stop the reply | Select the square that replaces the send button. What was written stays, marked **Stopped**. |
| Read earlier messages | Scroll up; the chat stops following the reply. **Jump to the latest message** (the round arrow button) takes you back down. |
| See how the model thought | Some models think first: **Thinking…** shows the last lines, then folds into **Thought for N s**, which you can select. It is not saved with the chat. |

## Leave while a reply is written

You can: the reply keeps being written when you open another chat, go to another page, reload or close the tab. Come back and it shows the reply from its start. A chat whose reply is still being written has a small spinner in the sidebar.

??? info "How many replies at once"
    - One reply at a time in a chat: send the next message once the reply is done.
    - Replies in up to three chats at once, unless your administrator set another number. A fourth is refused until one of them finishes; then select **Retry**.

## When a reply fails

A failed reply stays in the chat with the reason. Select **Retry** under the chat's last reply to ask again with the model now picked; the new reply takes its place. If it uses a tool that needs your approval, [it asks you again](tools.md#approve-a-tool).

If the model says the chat is too long for it, the chat tries once more by itself, with fewer of the older messages. Only if that fails too does the reply fail.

??? info "What the model sees afterwards"
    A failed reply is not sent to the model with your later messages. A stopped reply is. If you stopped the last reply, **Retry** is beside it too.

## Details of a reply

![A reply with a table and a line of code, each with its own copy button. Below the reply: the Copy button, the size in tokens and the ⓘ that names the model](../images/use/chat-reply-details.png)

Under each reply: how long it took (if you had the chat open), its size in tokens (point at the badge for the prompt, the reply and the total), and an ⓘ that names the model. While the chat is open, its newest reply also shows how much of the model's context the chat used (**Context: 12.3K of 25.8K tokens**).

In a long chat, the oldest messages stop going to the model once the chat no longer fits what the model reads at once; a line in the chat marks where. A model that uses tools can still search the chat's earlier messages when a question needs them, but it can miss a detail: for a new topic, start a new chat.

!!! note "Summaries of long chats"
    Your administrator can switch on summaries for a model. In a long chat, the model then writes a summary of the older messages, and the summary goes to the model in their place. Writing it counts in your usage, as a reply does. When more messages drop out, the model first updates the summary and then answers. That answer can take longer, with a slow model by minutes. The summary is written by AI and can leave out or get wrong what was said; select **Show summary** on the line where older messages stop going to the model to read it. It is kept encrypted with the chat, administrators do not see it in the console, and it is deleted with the chat. Summaries are off unless your administrator switches them on.

    ![A long chat: the line where older messages stop going to the model, with Show summary and the label that AI wrote the summary; under it a question, its answer and how much of the model's context the chat used](../images/use/chat-summary.png)

    ![The summary opened: the label that AI wrote it, the summary itself, and the model that wrote it and when](../images/use/chat-summary-dialog.png)

## Use a message again

Select the pencil beside your own message (**Use again**). Its text goes into the message box, after anything you have typed there. Change it if you like, and send it. It goes as a new message, and the earlier one stays in the chat.

Only the text comes back. Files you sent with the message are still in the chat. A message your organisation refused has no **Use again**, because its text is not kept.

## Copy an answer

Select **Copy** under an answer to use it elsewhere. A code block has its own button above it (**Copy code**), and a table has one below it (**Copy table**). **Copied** shows for a moment when it worked.

??? info "What a copy carries"
    - An answer and a table are copied twice: with their formatting, and as plain text. The program you paste into takes one of the two.
    - The formatted copy carries a mark that you normally do not see. It says that AI generated the text. If the answer has a signed receipt, the mark names it. Please leave the mark in place. Some editors and mail programs drop it when you paste or save.
    - The plain text of an answer is the answer as it is stored, without that mark. In a spreadsheet, each cell of a copied table lands in its own cell. Text that starts with `=`, `+`, `-` or `@` can become a formula there, in a table and also in a whole answer. Check such text before you paste it. If the spreadsheet warns about active content, paste without it or leave it switched off.
    - **Copy code** copies plain text only, without the mark.
    - The formatted copy has no pictures. A picture's description stands in its place, if it has one.

    How to check a text later is on [Checking content](checking-content.md).

## Titles, projects and search

![The sidebar: New chat, Search chats, a project with its settings and bin, and the chats by day](../images/use/chat-sidebar.png)

- **Rename a chat:** select the pencil beside its title in the top bar.
- **Projects** group chats. Select **New project** beside **Projects**. A project's **Project Settings** hold a description, a **System prompt** (instructions that go before every message in its chats) and **Files** (files that go with every message in its chats). A file too long to send whole is searched instead: the model looks up the parts it needs. **Project Settings** can also set the project's default model: its new chats start with it.
- **Move a chat into a project:** drag it onto the project, or use **Move to project**.
- **Search chats** finds chats by their title as you type, not by what was said in them.

![Search chats with a word typed: the sidebar lists the chats whose title matches](../images/use/chat-search.png)

??? info "More about the sidebar"
    The sidebar lists your most recent chats by when you used them (**Today**, **Yesterday**, **Previous 7 days**, **Previous 30 days**, **Older**); **Show more** loads older ones. **Collapse** (the arrow at the bottom) folds it into a narrow strip, and the logo opens it again. The narrow strip has a **New project** button too: it opens the sidebar with the name field ready. **No project** in **Move to project** takes a chat out of its project. Chats are yours: there is no way to share a chat with a colleague from the chat.

!!! warning "Deleting has no undo"
    **Delete** on a chat asks you to confirm first. Once you confirm, it is removed at once and cannot be brought back. Deleting a project asks first too, then erases all the chats in it. What happens to deleted chats on the server is on [Your data and privacy](privacy.md#deleting).

## On a phone

![The chat on a phone, with the round menu button in the bottom corner](../images/use/chat-phone.png){ width="280" }

The sidebar opens from the round menu button in a bottom corner, or from the logo. **Menu button** (**Left** or **Right**) in the sidebar puts it on the side of your thumb. On a phone, Enter starts a new line and the send button sends; a chat's actions (**Move to project**, **Delete**) are behind its ⋮ button.

## When it does not work

| You see | What to do |
|---|---|
| **No models** next to the message box | No model is offered to you yet. Tell your administrator. |
| **A reply is still being written in this chat. Wait for it, or stop it.** | Wait for the reply, or stop it, then send again. |
| **Rate limit reached** with **Replies are being written in 3 of your chats. Wait for one to finish.** | You reached the number of replies you can have at once. Select **Retry** once one is done. |
| **Rate limit reached** with **Try again in N s.** | Your organisation limits how many requests can be sent in a given time. Wait, then select **Retry**. |
| **The model did not start its reply within … s; it may be busy.** | Many people are using that model. Select **Retry**, try again later, or pick another model. |
| **The server restarted while this reply was being written.** | Select **Retry**. |
| **Copied as plain text only, without formatting** | The browser took the text, but not the formatting. Paste it as it is, or try another browser. |
| **Not copied: the browser refused** | Select the text and copy it with Ctrl+C (on a Mac, Cmd+C). |
| **Image generation is turned off in this version. …** | The model answered with a picture, or the request asked for one. This version makes no pictures: ask for the answer in words, or pick another model. |
| **… was not sent: the picture could not be read. …** | The file is damaged, or it has another format than its name says. Save it as PNG or JPEG and attach it again. |
| **… was not sent: the pictures together are over the limit for one request. …** | The chat has more pictures than one question can take (see [Knowledge](knowledge.md)). Ask about the older ones in a new chat, or make the pictures smaller. |
| **The model does not take pictures. …** | The chat could not warn you before sending: it did not know that this model cannot read pictures. **Retry** sends the picture again, so it does not help. Pick another model, or send the message again without the picture. Ask your administrator which models can read pictures. |
