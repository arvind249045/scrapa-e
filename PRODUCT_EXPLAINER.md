# Scrapa Product Explainer

## The shortest possible explanation

Scrapa is a web research and data collection worker made for AI agents and automated workflows. You give the larger system a question or a data request. Scrapa goes to the web, reads pages, deals with difficult sites, collects the useful information, and saves the result so it can be used later.

The product is not trying to be another search box. It is trying to be the worker behind the search box. A normal search product finds links. Scrapa is meant to open those links, understand what is on the pages, interact with websites when needed, collect information across many pages, and leave behind a usable dataset.

The clearest way to think about it is this. An AI can already reason and write. Scrapa gives that AI eyes, hands, and memory for the web.

## The problem it is solving

AI research often looks impressive in a chat but falls apart when the work gets large. The AI may read a few pages and produce a decent answer, but the source material disappears inside the conversation. If the same request is made tomorrow, the work starts again. If the job needs hundreds of pages, the conversation becomes expensive and crowded. If a website needs a login, a button click, a search form, or JavaScript, a simple page reader cannot finish the job. If Google blocks the request, the entire research flow can stop before it begins.

Scrapa is designed around those real problems. It separates collecting information from talking about information. The heavy web work happens in Scrapa. The AI receives only enough information to make decisions and explain results. The complete material is saved outside the conversation.

That separation matters because the valuable output is not only the final answer. The valuable output is also the evidence that produced the answer. Scrapa tries to preserve that evidence as a dataset with the original request, the pages visited, the content found, and the result of the run.

## Who the product is for

The current product is mainly for people building AI workflows. The clearest intended user is someone using an automation platform such as n8n and connecting an AI agent to tools. That person may be doing market research, company research, lead collection, price tracking, directory building, competitor monitoring, financial data gathering, or any other job that depends on information spread across the web.

It can also serve an internal research team. A researcher can ask the AI for an answer, while Scrapa handles the repeated page visits and stores the evidence. A data team can use it to turn a public website into a repeatable source. An operations team can take a successful research run and schedule it without asking an AI to rebuild the same method every time.

It is not yet aimed at a normal consumer who expects a polished website with a search box, project history, team accounts, and billing. Today it is a powerful service that sits behind another product or workflow.

## What using Scrapa feels like

A person starts with an outcome, such as understanding a market, comparing companies, collecting every item in a directory, or finding financial figures for a group of stocks. The AI decides whether the request is mainly research or mainly data collection.

For research, Scrapa returns enough page content for the AI to read, compare, quote, and explain. The full pages are still saved, but the AI gets useful evidence during the run.

For data collection, Scrapa keeps most of the content out of the conversation. It does the large job in the background, saves rows into files, and returns a short progress summary. This stops a job with hundreds of pages from flooding the AI with text and wasting money.

If a simple page request is enough, Scrapa uses the fast path. If the page depends on JavaScript, it can open a real browser. If the site tries to block automated visitors, it can try a more human looking browser. If the task needs clicking, typing, scrolling, or staying logged in, Scrapa can hold open a browser session and work through the website step by step.

At the end, the run becomes a saved dataset. A successful custom collection method can also become a saved script. The next time the same kind of job appears, the system can reuse the proven method instead of paying an AI to discover it again.

## The two product modes

Scrapa has a research mode and a mine mode. This is one of the most important product decisions in the project.

Research mode is for questions where the AI needs to read evidence and form a view. Examples include asking why a market is changing, how two products compare, what customers complain about, or whether a company looks attractive. Scrapa sends useful page content back to the AI, while still limiting the amount so the conversation stays manageable.

Mine mode is for requests where the main goal is a dataset. Examples include collecting a list of companies, gathering financial fields for five hundred stocks, extracting products from many pages, or building a directory. In this mode the rows are written to files and the AI sees only counts, file locations, and a small sample. The product treats the dataset as the main output and the conversation as the control panel.

This distinction prevents a common failure. Without it, a large data job gets treated like a reading exercise. Every page is pushed into the AI conversation again and again. That makes the work slower, more expensive, and harder to trust. Scrapa chooses the information flow based on the outcome the user actually wants.

## Quick web reading

The simplest job is turning a web page into clean readable text. Scrapa removes much of the page clutter and gives the AI the part a person would care about. This is the default path because it is fast and works for ordinary articles, product pages, company pages, and many public websites.

It can also take a screenshot when visual appearance matters. That is useful when the answer depends on layout, charts, labels, or something that cannot be understood from text alone.

For several pages, Scrapa can collect them together instead of forcing the AI to make one slow request after another. It can also follow links inside one website and gather a limited set of related pages. This supports work such as reading a company site, exploring a documentation area, or collecting pages from a small directory.

## Structured data collection

Many useful websites repeat the same shape. A shopping page repeats product cards. A directory repeats company entries. A table repeats rows. Scrapa can collect those repeating items and turn them into named fields such as company, price, rating, date, link, or category.

For larger jobs, it starts a background task and immediately gives the workflow a job reference. The workflow can check progress without keeping the AI waiting. This is important because serious collection work can take minutes and normal AI tool calls are expected to answer quickly.

The project already contains a practical example for Indian stock research. A saved collector can gather financial information for companies in major NSE indexes, continue from previous progress, refresh missing records, and produce both JSON and CSV outputs. This example shows the wider product idea. A one time research method can become a dependable reusable data product.

## Working with difficult websites

Websites are not equally easy to read. Some pages are plain and open. Some build their content only after a browser loads. Some detect automation. Some require cookies or a logged in session. Some show a block page even though the request technically succeeded.

Scrapa uses different levels of effort instead of treating every site the same. It begins with the fastest method. It can move to a real browser for dynamic pages. It can use a stealth focused browser for sites with stronger bot protection. For search results, it can try other search engines when one source is blocked or returns poor content.

From a product view, this means the user asks for information instead of choosing browser machinery. The system is trying to make recovery part of the service. A blocked source should become a change of route, not the end of the task.

This does not make blocking disappear. A website can still reject the server based on its network address, require a challenge, change its design, or forbid automated access. Scrapa improves the odds and gives the workflow more ways to recover, but it cannot promise access to every website.

## The visual browser worker

Scrapa can open a browser that both the AI and a person can observe. The AI receives a screenshot where interactive items are marked with numbers. It can then click item seven, type into item three, scroll, choose an option, press a key, or navigate to another page.

The numbering is a product choice that makes browser work easier to understand. The AI does not have to guess hidden page instructions. It sees roughly what a person sees and acts on the numbered item. After each action it receives a fresh view, so the process becomes a simple loop of look, decide, act, and look again.

The browser keeps its session open across actions. That means cookies, logins, and open tabs can remain available while the task continues. A person can watch the run live and see what the agent is doing. This is valuable for trust, debugging, and tasks where the operator wants to step in if something looks wrong.

This part of the product covers work that ordinary scraping cannot. It can search inside a site, pass through a form, open details hidden behind a click, handle a basic login flow, and read the final page. It is still best used for guided web work rather than unrestricted control of sensitive accounts.

## The research memory

Every research run can start with the original user request. As Scrapa visits pages, it records what was collected. When the run finishes, it combines the material into one dataset with the question, the source pages, the full saved content, counts, errors, and timing information.

This changes the product from a temporary scraper into a research memory. The final answer no longer has to be the only surviving artifact. The evidence can be inspected, processed, shared, or used by another workflow later.

If the AI forgets to close the run, Scrapa can close it after a period of inactivity. That protects the work from disappearing because the conversation ended in an unexpected way.

The current memory system has an important limit. It is mainly built to save datasets, not to search and understand old datasets through a polished user experience. The files can be fetched and reused by workflows, and saved scripts can create them again, but a full knowledge library with search, filtering, lineage, and comparison across past runs is not built yet.

## The script library

Some web jobs take discovery. The system has to learn where the information lives, what fields are reliable, how to move through the pages, and how to recover from partial failure. Doing that discovery again on every run wastes time and money.

Scrapa can save a successful collection method into a script library. Later, the AI can run that method by name without reading or rewriting its contents. A normal scheduled workflow can also run it directly without involving an AI at all.

This is where the project starts becoming more than a scraping tool. Each successful job can become a reusable capability. Over time, the library can hold proven collectors for specific sources and business questions. The AI is used to discover and adapt a method when needed. Routine production runs then use the saved method at much lower cost.

The product loop is therefore cumulative. First the AI explores. Then the method is tested. Then it is saved. Then future runs become a simple service call. That is one of the strongest ideas in the project.

## What the product produces

The immediate output may be clean page text, a screenshot, a set of structured records, a progress summary, or a browser observation. The lasting output is usually a dataset stored on disk.

Large collections can be saved as JSON, JSON Lines, or CSV files. These formats make the result useful outside the AI conversation. A workflow can download the file, place it in a database, send it to a spreadsheet, feed it into an analysis step, or expose it to another internal product.

The system also keeps job progress so a workflow can wait without repeatedly asking the AI whether the work is done. This lowers cost and makes long jobs behave more like normal business processes.

## How it fits with n8n and other AI systems

Scrapa uses a connection standard called MCP. In simple terms, MCP lets an AI see Scrapa as a collection of actions it is allowed to use. The AI can ask Scrapa to read a page, start a collection job, control a browser, check progress, or close a research run.

For n8n, Scrapa also offers normal web endpoints for job status, saved scripts, datasets, and files. This is a smart product split. The AI handles judgment and discovery. Normal workflow steps handle waiting, downloading, and moving data. Expensive reasoning is used only where reasoning adds value.

The service can run on a private machine and can be made temporarily reachable from outside through a secure tunnel. That makes it suitable for development, remote workflow testing, and small internal deployments.

## Human control and trust

Scrapa is designed so the operator can see more than a final answer. The visual browser can be watched live. Research runs keep source pages. Background jobs expose progress and failures. Partial collection work can survive a timeout instead of being silently discarded. Successful methods can be inspected and reused.

These choices are important because web automation is messy. A page can change, a field can move, or a collector can return empty values that look valid. A trustworthy product needs evidence, samples, counts, and visible progress. Scrapa has many of those foundations, though it does not yet provide a polished monitoring screen.

## Safety and access

The product can accept a private access token so only approved callers can use it. It also has controls that disable the most powerful custom code features when the service is exposed publicly. The temporary tunnel refuses unsafe settings unless the operator deliberately overrides the protection.

This matters because the custom collection tools are extremely powerful. On a private machine they give the AI flexibility to solve unusual tasks. On an open public address they would create serious risk. The current product treats private local use as the default and public exposure as something that needs stronger controls.

The browser may also hold login cookies. That means the deployment should be treated like a trusted internal worker, not a casual public website. Sensitive accounts, payment actions, destructive actions, and personal data need clear human rules before this becomes a broader product.

## The tutorial video maker

The repository also contains a separate web tutorial video product. It can inspect a website, find interactive controls, perform a sequence of actions, and record the browser as a video. The recording can show a moving cursor, click effects, typed text, and step labels.

Its intended experience is simple. A user asks for a tutorial that shows how to complete a task on a website. The AI inspects the page, plans the steps, drives the browser, and saves a video file.

This is related to the main Scrapa vision because both products give an AI control of a browser. However, it is currently a separate component with its own service and recordings. It should be understood as a second product experiment inside the same repository, not as the main reason Scrapa exists today.

In the future it could become a useful extension. A successful browser task could be turned into a training video, an onboarding guide, or proof that an automated process completed correctly. That connection is promising, but the current project does not yet present the research engine and the tutorial maker as one smooth user experience.

## What makes Scrapa different

The strongest difference is that Scrapa is designed around AI economics and AI failure patterns. It does not simply fetch pages. It decides how much content should enter the conversation. It moves long jobs into the background. It saves full evidence outside the chat. It can turn a discovered method into a reusable service. It gives an AI a numbered visual browser instead of making it guess how a page works.

Another difference is the path from research to operations. Many AI research tools end with an answer. Scrapa can end with a dataset and a proven collector. That means one successful investigation can become a repeatable workflow for daily, weekly, or monthly use.

The product is also honest about the fact that browser work and data collection are not the same. A browser is useful when interaction is required. A faster page reader is better when it is not. Scrapa tries to use each approach for the job it suits.

## Current product limits

Scrapa is an advanced internal platform, not a finished software product for the public. It has strong capabilities but very little direct user interface. Most people would need n8n, an AI client, or a developer to operate it.

The service currently assumes one main research run at a time. Two agents collecting unrelated material at the same moment can mix their work into one active dataset. That is acceptable for a single operator but not for a shared team product.

Old datasets are saved but are not yet organized into a proper searchable workspace. There is no polished project page where a user can browse previous runs, compare versions, approve results, or rerun a job with one click.

Web access is never guaranteed. Strong bot protection, network reputation, login challenges, design changes, and website rules can still stop a job. Stealth browser support has also been an active deployment problem, so the system may sometimes fall back to a more detectable browser.

The most flexible tools can run custom code. That is valuable for private development but raises the security bar for any hosted version. A real commercial service would need stronger isolation, user permissions, audit history, secret handling, and limits around what each job can reach.

There is also no complete business layer yet. Team management, customer accounts, billing, usage limits, service guarantees, source permissions, and a polished support experience are outside the current project.

## How mature the product is

The core is beyond a toy demo. It has real background jobs, saved progress, research datasets, multiple ways to read websites, browser interaction, access controls, automated tests, reusable scripts, and a working financial collection example.

At the same time, it is still being hardened through hands on testing. The repository shows active work around browser installation, timeouts, search blocking, data quality, safe public access, and deployment reliability. Those are signs of a serious prototype moving toward an internal production tool, not a finished general purpose platform.

The unusual two laptop development setup also reflects this stage. One machine is used to write and push changes. Another machine runs the heavy browser environment and verifies them. This is a development workflow, not a customer feature. It helps the project move while browser setup remains demanding.

## The best product direction

The most convincing future for Scrapa is a research operations platform. A user would describe the outcome in normal language. Scrapa would choose research or collection mode, show a plan, gather evidence, display progress, and return both an answer and a durable dataset. When the method proves reliable, the user could save it as a repeatable monitor or data feed.

The next layer should make everything already built easier to trust and use. That means a simple workspace for requests, live runs, sources, datasets, saved collectors, schedules, errors, and approvals. It also means clear separation between users so several jobs can run safely at once.

The product should keep the current division of labor. AI should handle judgment, adaptation, and explanation. Regular workflow code should handle waiting, storage, schedules, and repeat runs. That keeps cost predictable and makes the system easier to operate.

The saved script library could eventually become the product moat. Each reliable collector is knowledge about how to get a specific kind of information from a specific source. A strong library would make future jobs faster, cheaper, and more dependable than starting from a blank browser every time.

## What Scrapa is not

Scrapa is not a general search engine. It depends on existing websites and search sources.

It is not a magical bypass for every protected site. Access can still fail and website rules still matter.

It is not yet a full data warehouse. It creates and serves files, but long term organization and analysis are still separate concerns.

It is not yet a polished autonomous employee. The system can perform meaningful work, but people still need to define the goal, review important outputs, manage access, and decide what actions are safe.

It is not mainly a video product. The tutorial generator is a useful related experiment, while the center of the project is web research and data collection for AI workflows.

## The product in one final sentence

Scrapa is the web operations layer for an AI. It helps the AI find information, work through websites, collect large amounts of data, preserve the evidence, and turn successful one time research into a reusable business process.
