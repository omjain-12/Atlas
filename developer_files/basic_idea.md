# Atlas — High-Level Project Vision

## 1. Project Goal

Atlas is intended to become a **general-purpose AI system for autonomous computer work**.

The core idea is to move beyond an AI that only answers questions or generates content, toward an AI that can understand a user's objective and **carry out useful real-world work on the user's behalf**.

The system should ultimately be capable of taking a high-level goal from the user, understanding what needs to be done, performing the required work across different environments, handling intermediate problems, and returning a useful result to the user.

The project should remain **goal-oriented rather than implementation-oriented**. Specific technologies, frameworks, tools, protocols, models, and architectures should be decided independently as the project develops.

---

## 2. Autonomous Work

A major objective of Atlas is to support **autonomous, multi-step work** rather than isolated tool calls.

The system should be designed around the idea that a user can provide an objective such as:

> "Find suitable opportunities, collect the relevant information, organize it, and prepare the result for me."

The system should be able to determine the work required to accomplish that objective and perform the necessary steps with an appropriate level of autonomy.

The desired capabilities include:

- Understanding high-level user goals.
- Breaking goals into meaningful work.
- Performing multiple actions without requiring the user to guide every step.
- Working across different applications, websites, files, and services when necessary.
- Observing the current state of its environment.
- Making decisions based on what it observes.
- Handling unexpected situations.
- Recovering from failures where possible.
- Knowing when additional user input is genuinely necessary.
- Completing work rather than merely suggesting how the user could do it.
- Returning the outcome and relevant information to the user.

Autonomy should not mean blindly taking actions. The system should be able to recognize uncertainty, limitations, failures, and situations where user confirmation is appropriate.

---

## 3. Computer and Environment Interaction

Atlas should aim to work with the **actual environments in which users perform their work**.

This includes, depending on the task:

- Websites
- Desktop applications
- Browser environments
- Files and documents
- Online services
- APIs and external services
- Other software environments available to the user

The long-term vision is not limited to one particular type of interface.

The system should be capable of selecting or using whatever form of interaction is appropriate for accomplishing the user's goal.

The objective is therefore:

> **The AI should be able to work with the computer and digital environment, rather than merely talk about how the user could work with it.**

---

## 4. User-Centric Operation

Atlas should be built around the **individual user**, rather than treating every interaction as an isolated request.

The system should gradually develop an understanding of the user's:

- Preferences
- Goals
- Working patterns
- Repeated tasks
- Important context
- Past interactions
- Common decisions
- Relevant constraints
- Long-term objectives
- Useful personal context

This information should help the system provide increasingly personalized assistance.

The purpose of personalization is not simply to remember conversations. It is to enable the system to understand:

> **"Who am I helping, what are they trying to accomplish, and what context should influence how I help them?"**

---

## 5. Meaningful User Memory

A significant part of Atlas is the development of **useful, long-term memory**.

Memory should not be treated as simply storing every conversation or creating a large collection of embeddings.

The goal is to maintain useful knowledge about the user that can improve future work.

The system should be able to retain relevant information such as:

- Stable user preferences.
- Long-term goals.
- Important recurring requirements.
- Useful context about the user's work.
- Previous decisions.
- Repeated patterns.
- Relevant successes and failures.
- Information that helps avoid repeating previous mistakes.
- Context that improves future autonomous work.

Memory should be **selective and useful**, rather than indiscriminately storing everything.

The system should also be able to distinguish between information that is temporary and information that is genuinely useful over the long term.

---

## 6. Memory Should Improve Autonomous Work

Memory is not a separate feature whose only purpose is to answer questions about the past.

Its larger purpose is to make autonomous work progressively better.

For example, information learned during previous work should potentially help the system:

- Make better decisions in future tasks.
- Avoid previously encountered mistakes.
- Understand the user's preferred way of working.
- Reduce unnecessary questions.
- Recognize recurring tasks.
- Personalize future workflows.
- Understand the user's longer-term objectives.
- Maintain continuity between separate tasks.

The desired relationship is:

**User → Work → Experience → Useful Memory → Better Future Work**

The system should therefore become more useful through accumulated relevant experience, while avoiding unnecessary or harmful accumulation of information.

---

## 7. Continuity Across Tasks

Atlas should ultimately provide continuity rather than treating every user request as a completely new session.

A user's work may span:

- Multiple conversations.
- Multiple tasks.
- Different applications.
- Different days.
- Long-term projects.

Relevant context should be able to carry forward when it is useful.

The goal is for the system to understand that today's task may be related to something the user was doing previously, without requiring the user to repeatedly explain the same background.

---

## 8. Learning From Interaction

The system should be able to improve its understanding of the user through normal interaction.

When the user repeatedly demonstrates a preference, corrects the system, changes an approach, or establishes a recurring requirement, that information may become useful for future work.

However, the project should distinguish between:

- Temporary conversational context.
- Information useful for a particular task.
- Persistent user preferences.
- Long-term goals.
- Experience that should influence future behaviour.

The objective is **useful personalization**, not uncontrolled accumulation of user data.

---

## 9. Goal-Oriented Assistance

Atlas should focus on **outcomes rather than individual commands**.

Instead of requiring the user to explicitly specify every action, the system should increasingly understand the desired outcome and determine the necessary work.

For example, the user should ideally be able to express:

> "I need this completed."

rather than having to specify:

> "Open this application, click here, search this, copy this, open another application, paste this, and then do this."

The system's responsibility is to determine the work required while keeping the user informed and involved when appropriate.

---

## 10. Human Control and Trust

Autonomy should coexist with user control.

The system should not assume that every action is safe or that it always understands the user's intention perfectly.

The broader project should therefore value:

- Transparency about important actions.
- Appropriate user confirmation.
- Awareness of uncertainty.
- Recoverability from mistakes.
- Respect for user preferences.
- Appropriate boundaries around autonomous actions.
- The ability for the user to intervene.

The goal is an AI that can **act independently when appropriate while remaining understandable and controllable by the user**.

---

## 11. Broad and Extensible Scope

Atlas should not be designed around one particular application or one narrow automation.

The long-term vision is a system that can support many kinds of digital work.

Potential examples include:

- Research.
- Information gathering.
- Data organization.
- Document work.
- Repetitive computer tasks.
- Website interaction.
- Desktop workflows.
- Personal productivity.
- Multi-application workflows.
- Long-running projects.
- User-specific recurring work.

These are examples of the intended scope, not a fixed list of supported features.

---

## 12. Hierarchical Multi-Agent Architecture

Atlas operates using a **multi-agent hierarchy**, replacing the bottleneck of a single monolithic reasoning engine.
This consists of three specialized reasoning loops:

1. **The Main Agent (Orchestrator):** A highly capable model responsible for high-level planning, evaluating outcomes, and maintaining the overarching goal. It does not look at raw web code or UI trees.
2. **The Browser Agent (Web Worker):** A specialized reasoning agent that receives web-specific sub-tasks from the Main Agent. It parses the DOM, handles local errors (like pop-ups or CAPTCHAs), and independently executes the steps needed to complete its sub-task.
3. **The Desktop Agent (Windows Worker):** A specialized reasoning agent focused entirely on the operating system. It parses Windows UI Automation (UIA) trees and manages active windows to achieve its delegated sub-tasks.

This separation of concerns ensures that the Main Agent's context window remains clean, while the Capability Agents can focus entirely on the complexities of their specific environments.

---

## 13. Core Philosophy

The project should follow these high-level principles:

### Outcome over commands

Focus on what the user wants accomplished rather than only the individual actions they specify.

### Autonomy over manual orchestration

The system should increasingly be capable of carrying work forward without requiring constant user guidance.

### User context over isolated sessions

Relevant knowledge about the user should persist and improve future interactions.

### Useful memory over indiscriminate storage

Remember information because it is useful, not simply because it happened.

### Adaptability over rigid workflows

The system should be capable of dealing with changing environments and unexpected situations.

### Human control over blind autonomy

Autonomous behaviour should remain understandable, interruptible, and appropriately controlled.

### Reuse over unnecessary reinvention

Existing capabilities and technologies should be considered whenever they meaningfully support the project's goals.

### Goal evolution over fixed architecture

The project's goals should remain stable while implementation choices can evolve as we learn more.

---

# One-Sentence Vision

**Atlas aims to become a personalized AI system that can understand a user's goals, autonomously perform meaningful computer-based work across their digital environment, and use relevant long-term memory to become increasingly useful and personalized over time.**
