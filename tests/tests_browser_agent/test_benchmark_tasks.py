import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

from browser_agent import BrowserAgent, BrowserSessionManager, BrowserTask, TaskBudget
from browser_agent.models import TaskStatus
from browser_agent.session import ATLAS_PROFILE_DIR, CHROME_EXECUTABLE_PATH


@dataclass(frozen=True)
class BenchmarkTaskSpec:
    number: int
    level: str
    difficulty: str
    title: str
    objective: str
    instructions: List[str]
    constraints: List[str]
    expected_outcome: str
    max_actions: int
    max_time_seconds: int

    def build_task(
        self,
        max_actions: Optional[int] = None,
        max_time_seconds: Optional[int] = None,
    ) -> BrowserTask:
        return BrowserTask(
            objective=self.objective,
            instructions=list(self.instructions),
            constraints=list(self.constraints),
            expected_outcome=self.expected_outcome,
            budget=TaskBudget(
                max_actions=(
                    max_actions if max_actions is not None else self.max_actions
                ),
                max_time_seconds=(
                    max_time_seconds
                    if max_time_seconds is not None
                    else self.max_time_seconds
                ),
                max_consecutive_failures=6,
                max_replans=3,
            ),
        )


BENCHMARK_TASKS: dict[int, BenchmarkTaskSpec] = {
    1: BenchmarkTaskSpec(
        number=1,
        level="Level 1 — Basic tasks",
        difficulty="Easy",
        title="Compare smartphones before buying",
        objective=(
            "I want to purchase a new Android smartphone in India with a maximum budget of ₹15,000. "
            "Research currently available smartphones and help me choose the best one."
        ),
        instructions=[
            "Search Amazon, Flipkart, and official brand websites.",
            "Find at least 7 smartphones with their complete specification within my budget",
            "important = Compare their processors, RAM, storage, display, camera, battery, charging speed, software updates, and warranty.",
            "Check current selling prices and customer ratings.",
            "Identify the three best options.",
            "Recommend one final smartphone based on overall value for money.",
        ],
        constraints=[
            "Maximum budget is ₹15,000, including discounts only when they are generally available.",
            "Do not include refurbished or second-hand phones.",
            "Do not confuse different variants of the same phone.",
            "Do not purchase anything.",
            "Use current prices and reliable sources.",
        ],
        expected_outcome=(
            "A comparison table of 7 smartphones, links to their product pages, "
            "a top-three shortlist, and one final recommendation with clear reasoning."
        ),
        max_actions=70,
        max_time_seconds=600,
    ),
    2: BenchmarkTaskSpec(
        number=2,
        level="Level 1 — Basic tasks",
        difficulty="Easy",
        title="Find a restaurant for a dinner",
        objective=(
            "Find a good restaurant near IIT Kharagpur for a dinner outing with four friends "
            "on Saturday, 26 December 2026, at approximately 8 PM. Our total food budget is ₹2,500."
        ),
        instructions=[
            "Search Google Maps, restaurant websites, and food platforms.",
            "Find at least 7 restaurants within a reasonable distance of IIT Kharagpur.",
            "Check their ratings, recent customer reviews, menus, and approximate prices.",
            "Prefer restaurants with comfortable seating and a good variety of vegetarian and non-vegetarian food.",
            "Calculate the estimated total bill for four people.",
            "Identify which restaurants accept reservations or table bookings.",
        ],
        constraints=[
            "Do not recommend places that are permanently closed.",
            "Prefer places with recent reviews.",
            "Do not invent menu prices or opening hours.",
            "Do not book a table.",
        ],
        expected_outcome=(
            "A shortlist of 7 restaurants, with location, distance, ratings, estimated bill, "
            "menu links, and reservation details. Recommend the best three."
        ),
        max_actions=70,
        max_time_seconds=600,
    ),
    3: BenchmarkTaskSpec(
        number=3,
        level="Level 1 — Basic tasks",
        difficulty="Easy",
        title="Compare prepaid mobile recharge plans",
        objective=(
            "I want to find the best prepaid mobile recharge plan in India for a regular smartphone "
            "user who needs approximately 2 GB of internet data per day, unlimited calling, and a "
            "validity of at least 28 days."
        ),
        instructions=[
            "Research current prepaid plans from Jio, Airtel, Vi, and BSNL.",
            "Find plans that meet the requirements.",
            "Compare their prices, validity, daily data, SMS benefits, calling, and additional benefits.",
            "Check the official telecom operator websites for the latest plan details.",
            "Identify the cheapest suitable plan and the best overall-value plan.",
        ],
        constraints=[
            "Use current plans, not outdated recharge information.",
            "Distinguish unlimited 5G benefits from regular daily data.",
            "Do not recommend plans that fail the basic requirements without clearly identifying the difference.",
            "Do not recharge any number.",
        ],
        expected_outcome=(
            "A comparison table with at least two suitable plans per operator where available, "
            "official recharge links, and the best overall recommendation."
        ),
        max_actions=70,
        max_time_seconds=600,
    ),
    4: BenchmarkTaskSpec(
        number=4,
        level="Level 2 — Multi-website tasks",
        difficulty="Medium",
        title="Find and track my latest online order",
        objective=(
            "Find my most recent Amazon or Flipkart purchase using my signed-in Gmail account "
            "and determine its current delivery status."
        ),
        instructions=[
            "Open Gmail and search for order confirmation emails from Amazon and Flipkart received during the last 90 days.",
            "Identify the most recent genuine purchase.",
            "Extract the product name, order ID, order date, amount, and expected delivery date.",
            "Open the corresponding order tracking page in the relevant shopping website.",
            "Check the latest delivery status and identify whether the package has been dispatched, shipped, delayed, or delivered.",
            "Check whether any delivery-related notification has arrived by email.",
        ],
        constraints=[
            "Do not open unrelated emails.",
            "Do not cancel or modify the order.",
            "Do not change any account settings.",
            "Do not expose personal information in the report.",
            "If no matching order exists, report that instead of making up details.",
        ],
        expected_outcome=(
            "A report containing the latest order details, current tracking status, "
            "expected delivery date, and tracking link."
        ),
        max_actions=85,
        max_time_seconds=900,
    ),
    5: BenchmarkTaskSpec(
        number=5,
        level="Level 2 — Multi-website tasks",
        difficulty="Medium",
        title="Prepare a grocery shopping basket",
        objective=(
            "Prepare a grocery shopping basket worth no more than ₹1,500 using available grocery "
            "delivery platforms in my saved delivery location.\n\n"
            "SHOPPING LIST:\n"
            "- Wheat flour: 2 kg\n"
            "- Rice: 2 kg\n"
            "- Milk: 2 litres\n"
            "- Eggs: 12 pieces\n"
            "- Bananas: 1 dozen\n"
            "- Onions: 1 kg\n"
            "- Tomatoes: 1 kg\n"
            "- Potatoes: 2 kg\n"
            "- Cooking oil: 1 litre\n"
            "- Detergent: 1 pack"
        ),
        instructions=[
            "Check Blinkit, Zepto, Swiggy Instamart, and BigBasket wherever accessible.",
            "Compare available brands, quantities, and prices for every item in the shopping list.",
            "Calculate the complete basket cost, including delivery fees, handling fees, and other charges.",
            "Find the cheapest platform that can deliver the complete list.",
            "Add the selected products to its shopping cart.",
        ],
        constraints=[
            "Total payable amount must not exceed ₹1,500.",
            "Maintain the specified quantities.",
            "Do not select unavailable products.",
            "Do not substitute products without explaining the difference.",
            "Do not place the order or make any payment.",
        ],
        expected_outcome=(
            "A complete item-wise price comparison, selected platform, final basket, "
            "total payable amount, and a populated cart ready for checkout."
        ),
        max_actions=110,
        max_time_seconds=1200,
    ),
    6: BenchmarkTaskSpec(
        number=6,
        level="Level 2 — Multi-website tasks",
        difficulty="Medium",
        title="Find suitable train tickets",
        objective=(
            "Find suitable direct train tickets for two adults travelling from Kharagpur (KGP) to Puri (PURI) on "
            "16 January 2027 and returning from Puri (PURI) to Kharagpur (KGP) on 18 January 2027, comparing "
            "Sleeper (SL) and 3AC (3A) timings, fares, and actual seat availability using IRCTC and other "
            "reliable railway information sources."
        ),
        instructions=[
            "Open IRCTC (https://www.irctc.co.in/nget/train-search) as the primary source and dismiss any initial language or alert popups before interacting with the search form.",
            "Type the origin/destination and select the matching station from the autocomplete dropdown (KHARAGPUR - KGP and PURI - PURI), set the exact journey date (16/01/2027 for outbound, 18/01/2027 for return), and ensure any open calendar popup is closed (click the date tile or press Escape) before clicking Search Trains.",
            "For both outbound (16 January 2027) and return (18 January 2027) journeys, review direct trains offering Sleeper (SL) and 3AC (3A) classes.",
            "Expand/refresh the SL and 3A class options on candidate trains to check actual seat availability and per-adult fares; cross-check on ixigo or another reliable railway platform if IRCTC does not show live availability or fares.",
            "Save the outbound results to a scratch file before running the return search, then compare departure times, arrival times, journey duration, fares, and seat availability for both directions.",
            "Identify the best outbound and return direct train combination and calculate the estimated total round-trip ticket cost for two adults (2× single-adult fare per leg).",
        ],
        constraints=[
            "Use the exact travel dates: 16 January 2027 (Kharagpur to Puri) and 18 January 2027 (Puri to Kharagpur).",
            "Always select valid station options from autocomplete dropdowns and close any open calendar or modal overlay before clicking Search.",
            "Check actual seat availability and fares for SL and 3A rather than assuming seats are available.",
            "Clearly distinguish confirmed availability (AVAILABLE), RAC, waitlist (WL), and unavailable/regret tickets, and note explicitly if a train uses Hijli (HIJ) instead of Kharagpur Jn (KGP).",
            "Do not book any ticket or proceed to passenger booking checkout.",
            "Do not make payments.",
        ],
        expected_outcome=(
            "A comparison of suitable trains for both directions, including train numbers, "
            "timings, fares, availability, and the best recommended combination."
        ),
        max_actions=90,
        max_time_seconds=900,
    ),
    7: BenchmarkTaskSpec(
        number=7,
        level="Level 3 — Research and decision-making",
        difficulty="Hard",
        title="Plan a complete weekend trip",
        objective=(
            "Plan a complete three-day trip from Kharagpur to Puri for two adults from "
            "16 January to 18 January 2027. The total budget for both travellers combined is ₹15,000.\n\n"
            "ADDITIONAL REQUIREMENTS:\n"
            "After completing the initial itinerary, revise it with these changed requirements:\n"
            "- The total budget is reduced from ₹15,000 to ₹12,000.\n"
            "- Accommodation must have an attached bathroom.\n"
            "- We want to spend more time at the beach and less time visiting temples."
        ),
        instructions=[
            "Find suitable trains for the onward and return journeys.",
            "Find at least five hotels or budget accommodations in Puri.",
            "Compare accommodation prices, location, reviews, room facilities, and cancellation policies.",
            "Identify the best tourist attractions and activities in Puri.",
            "Prepare a realistic day-wise sightseeing itinerary.",
            "Research local transportation options and their estimated costs.",
            "Estimate food expenses for both travellers.",
            "Include sightseeing tickets, local transportation, accommodation, and other necessary expenses.",
            "Prepare a detailed budget.",
            "After completing the initial itinerary, revise it under the additional requirements (₹12,000 budget, attached bathroom, more beach time and less temple time).",
        ],
        constraints=[
            "Do not exceed the revised budget in the final itinerary.",
            "Do not exclude necessary expenses just to reduce the estimated cost.",
            "Do not invent hotel availability or train availability.",
            "Do not make any bookings.",
        ],
        expected_outcome=(
            "An initial trip plan, a revised trip plan, hotel comparisons, a day-wise timetable, "
            "transport details, and a complete expense breakdown for both travellers."
        ),
        max_actions=120,
        max_time_seconds=1200,
    ),
    8: BenchmarkTaskSpec(
        number=8,
        level="Level 3 — Research and decision-making",
        difficulty="Hard",
        title="Audit my email subscriptions and recurring expenses",
        objective=(
            "Analyze my Gmail inbox to identify recurring subscriptions and online services that "
            "may be charging me regularly. Help me understand where my money is going and identify "
            "potential savings."
        ),
        instructions=[
            "Search my Gmail emails from the last six months.",
            "Look for receipts, payment confirmations, invoices, and subscription renewal notifications.",
            "Identify recurring services such as streaming platforms, cloud storage, software subscriptions, memberships, and other online services.",
            "For each service, identify its name, payment amount, payment frequency, latest payment date, and next renewal date where available.",
            "Identify services that appear unused or duplicated based on available email evidence.",
            "Calculate estimated monthly and annual subscription expenses.",
            "Research the current cancellation process for each identified service.",
            "Prepare a prioritized list of subscriptions that could potentially be cancelled or reduced.",
            "I want to do this task very fast, so you can open multiple tabs and do parallel work",
        ],
        constraints=[
            "Only inspect emails relevant to financial transactions and subscriptions.",
            "Do not infer usage from payment emails alone.",
            "Clearly distinguish confirmed recurring payments from suspected subscriptions.",
            "Do not cancel anything.",
            "Do not make payments or modify account settings.",
            "Never expose passwords, OTPs, or payment credentials.",
        ],
        expected_outcome=(
            "A subscription audit with a table of all identified services, spending calculations, "
            "renewal information, potential savings, and cancellation instructions."
        ),
        max_actions=120,
        max_time_seconds=1200,
    ),
    9: BenchmarkTaskSpec(
        number=9,
        level="Level 3 — Research and decision-making",
        difficulty="Hard",
        title="Search for suitable job opportunities",
        objective=(
            "Find 10 genuine AI/ML Engineer, Machine Learning Intern, or Python Developer internship "
            "opportunities in India that are suitable for a student with Python, C++, machine learning, "
            "NLP, LLM, RAG, and web development knowledge.\n\n"
            "PREFERENCES:\n"
            "- Remote opportunities are preferred.\n"
            "- Hybrid opportunities are acceptable.\n"
            "- Internship duration should ideally be 2–3 months.\n"
            "- Prefer paid internships.\n"
            "- Consider startups as well as established companies.\n\n"
            "CANDIDATE PROFILE:\n"
            "A dual-degree Chemical Engineering student at IIT Kharagpur with experience as an AI/ML "
            "Intern at Lepton Software and a Research Intern at Sonic Tensor.ai. Skills include Python, "
            "C++, PyTorch, TensorFlow, NLP, Transformers, RAG, LangChain, LangGraph, FastAPI, and MERN "
            "stack development. Has worked on graph-based traffic intelligence and NLP/sequence modelling projects."
        ),
        instructions=[
            "Search LinkedIn, Naukri, Indeed, Wellfound, and official company career websites.",
            "Find 10 relevant openings posted within the last 30 days.",
            "Verify that each job listing is still active.",
            "Collect company name, role, location, stipend, duration, skills required, eligibility criteria, and application link.",
            "Compare the listed requirements against the candidate profile described in this prompt.",
            "Rank the opportunities based on suitability.",
            "Prepare a tailored cover letter for the best three opportunities.",
        ],
        constraints=[
            "Do not include expired, fake, or unverifiable openings.",
            "Do not invent stipend figures or job requirements.",
            "Do not submit applications.",
            "Do not contact recruiters.",
            "Do not modify any existing resume.",
        ],
        expected_outcome=(
            "A ranked table of 10 opportunities with direct application links, "
            "suitability analysis, and three tailored cover letters ready for review."
        ),
        max_actions=120,
        max_time_seconds=1500,
    ),
    10: BenchmarkTaskSpec(
        number=10,
        level="Level 4 — Advanced agent workflows",
        difficulty="Very Hard",
        title="Organize a birthday party from scratch",
        objective=(
            "Organize a birthday dinner for six people in Kharagpur on Saturday, 26 December 2026. "
            "The overall budget is ₹6,000, including dinner and a birthday cake."
        ),
        instructions=[
            "Find at least five restaurants near IIT Kharagpur suitable for a birthday dinner.",
            "Check their menus, ratings, recent reviews, and estimated cost for six people.",
            "Identify restaurants with comfortable seating and suitable vegetarian and non-vegetarian options.",
            "Check whether they accept table reservations for six people at approximately 8 PM.",
            "Find nearby bakeries and shortlist at least three birthday cakes costing less than ₹1,000.",
            "Compare cake sizes, flavours, prices, and availability.",
            "Estimate the complete cost of dinner and cake.",
            "Prepare the best possible combination within the budget.",
        ],
        constraints=[
            "Dinner and cake combined must cost no more than ₹6,000.",
            "Do not assume discounts or complimentary items.",
            "Do not select a cake without checking its price.",
            "Do not place cake orders or restaurant reservations.",
            "Do not make payments.",
        ],
        expected_outcome=(
            "A complete birthday plan with restaurant and cake comparisons, estimated expenses, "
            "reservation details, cake ordering links, and one final recommended combination."
        ),
        max_actions=130,
        max_time_seconds=1500,
    ),
    11: BenchmarkTaskSpec(
        number=11,
        level="Level 4 — Advanced agent workflows",
        difficulty="Very Hard",
        title="Handle a delayed online delivery",
        objective=(
            "Investigate whether any of my recent Amazon or Flipkart orders have been delayed "
            "and prepare a customer-support complaint for the most relevant delayed order."
        ),
        instructions=[
            "Search my Gmail inbox for Amazon and Flipkart order confirmations from the last 60 days.",
            "Identify orders whose expected delivery date has already passed or whose tracking status indicates a delay.",
            "Open the relevant order tracking pages.",
            "Compare the original expected delivery date with the latest delivery estimate.",
            "Check for delivery-related notifications from the seller or platform.",
            "Identify the most seriously delayed order.",
            "Research the platform's official customer-support procedure.",
            "Prepare a polite complaint requesting an explanation and a revised delivery date.",
            "Include the order details and relevant delivery history in the complaint draft.",
        ],
        constraints=[
            "Do not cancel the order.",
            "Do not request a refund unless the platform's documented policy makes it relevant and the user explicitly requested one.",
            "Do not send the complaint.",
            "Do not modify delivery addresses or contact details.",
            "Do not assume an order is delayed if the updated delivery date has not passed.",
        ],
        expected_outcome=(
            "A list of potentially delayed orders, supporting tracking information, "
            "the most relevant case, and a complete customer-support complaint ready to send."
        ),
        max_actions=130,
        max_time_seconds=1500,
    ),
    12: BenchmarkTaskSpec(
        number=12,
        level="Level 4 — Advanced agent workflows",
        difficulty="Expert",
        title="Complete a multi-website holiday booking preparation",
        objective=(
            "Organize a five-day family holiday to Darjeeling for four adults travelling from Kolkata "
            "between 6 February and 10 February 2027. The total budget for all four travellers must not "
            "exceed ₹35,000.\n\n"
            "CHANGE OF REQUIREMENTS:\n"
            "After preparing the first version, revise the plan with these new conditions:\n"
            "- The budget is reduced to ₹30,000.\n"
            "- One traveller prefers to avoid long road journeys.\n"
            "- Breakfast must be included in the hotel price.\n"
            "- We would rather spend more time sightseeing than travelling between distant attractions.\n"
            "Update the original plan while retaining as much of the original research as possible."
        ),
        instructions=[
            "Research train options from Kolkata to New Jalpaiguri and return.",
            "Compare train timings, ticket prices, and availability for four adults.",
            "Find transportation options from New Jalpaiguri to Darjeeling.",
            "Search Booking.com, MakeMyTrip, Goibibo, and other reliable platforms for accommodation.",
            "Shortlist at least five properties that can accommodate four adults.",
            "Compare room prices, breakfast availability, location, guest reviews, and cancellation policies.",
            "Find sightseeing locations and realistic travel routes for five days.",
            "Research shared taxis, local transportation, food costs, and sightseeing expenses.",
            "Calculate a complete trip budget.",
            "Select the best combination of transportation and accommodation based on the budget.",
            "Revise the first version under the CHANGE OF REQUIREMENTS while retaining as much of the original research as possible.",
        ],
        constraints=[
            "Do not exceed ₹30,000 in the final version.",
            "Include all four travellers in calculations.",
            "Do not invent availability or prices.",
            "Clearly identify non-refundable accommodation.",
            "Do not book tickets, hotels, taxis, or activities.",
            "Do not make payments.",
        ],
        expected_outcome=(
            "Two versions of the complete holiday plan, a comparison of what changed, "
            "train and accommodation comparisons, a detailed day-wise itinerary, and a final "
            "expense sheet covering all four travellers."
        ),
        max_actions=160,
        max_time_seconds=2100,
    ),
}

TASK_12_FOLLOWUP_PROMPT = (
    "I have now decided that we will travel with five people instead of four. "
    "Keep the budget unchanged. Update the complete itinerary and tell me which existing "
    "bookings or selections would need to change. Do not start the research from scratch."
)


def list_tasks() -> None:
    print("Available Atlas benchmark tasks:")
    for number, spec in BENCHMARK_TASKS.items():
        print(f"  [{number:>2}] ({spec.difficulty:<9} | {spec.level}) {spec.title}")


def build_session(headless: bool) -> BrowserSessionManager:
    if headless:
        return BrowserSessionManager(headless=True)
    return BrowserSessionManager(
        headless=False,
        user_data_dir=str(ATLAS_PROFILE_DIR),
        profile_name="Default",
        executable_path=CHROME_EXECUTABLE_PATH,
    )


def save_and_print_result(label: str, result, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    print(f"\n=== {label} ===")
    print(f"Status : {result.status.value}")
    print(f"Actions: {result.execution_metadata.total_actions}")
    print(f"Time   : {result.execution_metadata.total_time_seconds:.1f}s")
    print(f"Summary: {result.summary}")
    if result.outcome and result.outcome.evidence:
        print(f"Evidence: {json.dumps(result.outcome.evidence, ensure_ascii=False)}")
    if result.errors:
        print(
            f"Errors : {json.dumps([e.model_dump() for e in result.errors], ensure_ascii=False)}"
        )
    print(f"Saved  : {output_path}")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Run a numbered Atlas browser benchmark task (1-12) from the CLI."
    )
    parser.add_argument(
        "task_number",
        nargs="?",
        type=int,
        help="Task number to run (1-12).",
    )
    parser.add_argument(
        "-t",
        "--task",
        type=int,
        dest="task_flag",
        help="Task number to run (1-12), alternative to positional task_number.",
    )
    parser.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="List all numbered benchmark tasks and exit.",
    )
    parser.add_argument(
        "--followup",
        action="store_true",
        help="For task 12, run the follow-up 5-traveller modification challenge after completion.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run in an isolated headless Chromium session instead of the Atlas Chrome profile.",
    )
    parser.add_argument(
        "--max-actions",
        type=int,
        default=None,
        help="Override TaskBudget.max_actions for this run.",
    )
    parser.add_argument(
        "--max-time",
        type=int,
        default=None,
        help="Override TaskBudget.max_time_seconds for this run.",
    )

    args = parser.parse_args()

    if args.list:
        list_tasks()
        return 0

    if (
        args.task_number is not None
        and args.task_flag is not None
        and args.task_number != args.task_flag
    ):
        parser.error(
            "Conflicting task numbers provided via positional argument and --task."
        )

    selected = args.task_flag if args.task_flag is not None else args.task_number
    if selected is None:
        list_tasks()
        print()
        parser.error(
            "Specify a task number (1-12), e.g.: python tests/tests_browser_agent/test_benchmark_tasks.py 1"
        )

    if selected not in BENCHMARK_TASKS:
        list_tasks()
        print()
        parser.error(f"Invalid task number {selected}. Choose a number from 1 to 12.")

    if args.followup and selected != 12:
        parser.error("--followup is only supported with task 12.")

    load_dotenv(ROOT_DIR / ".env")
    spec = BENCHMARK_TASKS[selected]
    task = spec.build_task(
        max_actions=args.max_actions,
        max_time_seconds=args.max_time,
    )

    print(
        f"Running Task {spec.number}: {spec.title} [{spec.difficulty} | {spec.level}]"
    )
    print(
        f"Budget: max_actions={task.budget.max_actions}, max_time_seconds={task.budget.max_time_seconds}"
    )

    session = build_session(headless=args.headless)
    try:
        result = BrowserAgent.run(task, session_manager=session)
        output_path = ROOT_DIR / "logs" / f"benchmark_task_{spec.number}_result.json"
        save_and_print_result(f"Task {spec.number}: {spec.title}", result, output_path)

        if args.followup and selected == 12:
            if result.status != TaskStatus.COMPLETED:
                print(
                    "\nSkipping Task 12 follow-up because initial Task 12 did not complete."
                )
                return 1
            followup_task = BrowserTask(
                objective=(
                    f"{TASK_12_FOLLOWUP_PROMPT}\n\n"
                    f"PRIOR COMPLETED TASK 12 CONTEXT (retain and reuse existing open tabs/research):\n"
                    f"{result.summary}"
                ),
                instructions=[
                    "Reuse the existing research and open browser tabs from Task 12 rather than starting from scratch.",
                    "Keep the final revised budget unchanged at ₹30,000 for all five travellers.",
                    "Update the complete itinerary and explicitly identify which existing selections/bookings must change.",
                ],
                constraints=list(spec.constraints),
                expected_outcome=(
                    "An updated 5-person Darjeeling itinerary within the ₹30,000 budget, "
                    "plus a clear breakdown of which prior selections or bookings need to change."
                ),
                budget=TaskBudget(
                    max_actions=(
                        args.max_actions if args.max_actions is not None else 90
                    ),
                    max_time_seconds=(
                        args.max_time if args.max_time is not None else 1200
                    ),
                    max_consecutive_failures=6,
                    max_replans=3,
                ),
            )
            followup_result = BrowserAgent.run(followup_task, session_manager=session)
            followup_path = ROOT_DIR / "logs" / "benchmark_task_12_followup_result.json"
            save_and_print_result(
                "Task 12 Follow-up (5 travellers)", followup_result, followup_path
            )
            return 0 if followup_result.status == TaskStatus.COMPLETED else 1

        return 0 if result.status == TaskStatus.COMPLETED else 1
    finally:
        session.stop()


if __name__ == "__main__":
    raise SystemExit(main())
