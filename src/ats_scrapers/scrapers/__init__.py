"""ATS scrapers — one class per platform.

Each scraper is a thin, dependency-light fetch+parse layer that returns
`Job` instances. Discovery, enrichment, deduplication, and publishing are
kept outside the public scraper API so each scraper stays usable on its own.

>>> from ats_scrapers.scrapers import GreenhouseScraper
>>> jobs = GreenhouseScraper("anthropic").fetch()
"""

from ats_scrapers.scrapers.adp import ADPWorkforceNowScraper
from ats_scrapers.scrapers.amazon import AmazonScraper
from ats_scrapers.scrapers.apple import AppleScraper
from ats_scrapers.scrapers.applicantpro import ApplicantProScraper
from ats_scrapers.scrapers.applicantstack import ApplicantStackScraper
from ats_scrapers.scrapers.applitrack import AppliTrackScraper
from ats_scrapers.scrapers.apploi import ApploiScraper
from ats_scrapers.scrapers.arbetsformedlingen import ArbetsformedlingenScraper
from ats_scrapers.scrapers.ashby import AshbyScraper
from ats_scrapers.scrapers.avature import AvatureScraper
from ats_scrapers.scrapers.bamboohr import BambooHRScraper
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry, get_scraper
from ats_scrapers.scrapers.beisen import BeisenScraper
from ats_scrapers.scrapers.beisen_legacy import BeisenLegacyScraper
from ats_scrapers.scrapers.bending_spoons import BendingSpoonsScraper
from ats_scrapers.scrapers.betterteam import BetterteamScraper
from ats_scrapers.scrapers.bite import BiteScraper
from ats_scrapers.scrapers.bizneo import BizneoScraper
from ats_scrapers.scrapers.brassring import BrassRingScraper
from ats_scrapers.scrapers.breezy import BreezyScraper
from ats_scrapers.scrapers.brightermonday import BrighterMondayScraper
from ats_scrapers.scrapers.builtin import BuiltInScraper
from ats_scrapers.scrapers.bundesagentur import BundesagenturScraper
from ats_scrapers.scrapers.bytedance import BytedanceScraper
from ats_scrapers.scrapers.career_site import CareerSiteScraper
from ats_scrapers.scrapers.careerplug import CareerPlugScraper
from ats_scrapers.scrapers.catsone import CatsOneScraper
from ats_scrapers.scrapers.clearcompany import ClearCompanyScraper
from ats_scrapers.scrapers.comeet import ComeetScraper
from ats_scrapers.scrapers.compleo import CompleoScraper
from ats_scrapers.scrapers.concludis import ConcludisScraper
from ats_scrapers.scrapers.cornerstone import CornerstoneScraper
from ats_scrapers.scrapers.coveto import CovetoScraper
from ats_scrapers.scrapers.crelate import CrelateScraper
from ats_scrapers.scrapers.darwinbox import DarwinboxScraper
from ats_scrapers.scrapers.dayforce import DayforceScraper
from ats_scrapers.scrapers.dvinci import DvinciScraper
from ats_scrapers.scrapers.easycruit import EasyCruitScraper
from ats_scrapers.scrapers.edjoin import EdJoinScraper
from ats_scrapers.scrapers.eightfold import EightfoldScraper
from ats_scrapers.scrapers.emploitic import EmploiticScraper
from ats_scrapers.scrapers.emply import EmplyScraper
from ats_scrapers.scrapers.eploy import EployScraper
from ats_scrapers.scrapers.eures import EuresScraper
from ats_scrapers.scrapers.factorial import FactorialScraper
from ats_scrapers.scrapers.feishu_hire import FeishuHireScraper
from ats_scrapers.scrapers.gem import GemScraper
from ats_scrapers.scrapers.getonbrd import GetOnBrdScraper
from ats_scrapers.scrapers.google import GoogleScraper
from ats_scrapers.scrapers.gr8people import Gr8PeopleScraper
from ats_scrapers.scrapers.greenhouse import GreenhouseScraper
from ats_scrapers.scrapers.greeting import GreetingScraper
from ats_scrapers.scrapers.gupy import GupyScraper
from ats_scrapers.scrapers.gusto import GustoScraper
from ats_scrapers.scrapers.harri import HarriScraper
from ats_scrapers.scrapers.herp import HerpScraper
from ats_scrapers.scrapers.higherme import HigherMeScraper
from ats_scrapers.scrapers.hireology import HireologyScraper
from ats_scrapers.scrapers.hiretrue import HireTrueScraper
from ats_scrapers.scrapers.hiringthing import HiringThingScraper
from ats_scrapers.scrapers.homerun import HomerunScraper
from ats_scrapers.scrapers.hrmos import HrmosScraper
from ats_scrapers.scrapers.icims import iCIMSScraper
from ats_scrapers.scrapers.infojobs_es import InfoJobsSpainScraper
from ats_scrapers.scrapers.isolved_hire import IsolvedHireScraper
from ats_scrapers.scrapers.jazzhr import JazzHRScraper
from ats_scrapers.scrapers.jd import JDScraper
from ats_scrapers.scrapers.jibe import JibeScraper
from ats_scrapers.scrapers.jobbankca import JobBankCAScraper
from ats_scrapers.scrapers.jobberman import JobbermanScraper
from ats_scrapers.scrapers.jobs_cz import JobsCzScraper
from ats_scrapers.scrapers.jobsch import JobsChScraper
from ats_scrapers.scrapers.jobscore import JobScoreScraper
from ats_scrapers.scrapers.jobtoolz import JobtoolzScraper
from ats_scrapers.scrapers.jobvite import JobviteScraper
from ats_scrapers.scrapers.join_com import JoinComScraper
from ats_scrapers.scrapers.kallidus import KallidusScraper
from ats_scrapers.scrapers.keka import KekaScraper
from ats_scrapers.scrapers.lever import LeverScraper
from ats_scrapers.scrapers.magnit import MagnitScraper
from ats_scrapers.scrapers.manatal import ManatalScraper
from ats_scrapers.scrapers.manfred import ManfredScraper
from ats_scrapers.scrapers.mercor import MercorScraper
from ats_scrapers.scrapers.meta import MetaScraper
from ats_scrapers.scrapers.moka import MokaScraper
from ats_scrapers.scrapers.mycareersfuture import MyCareersFutureScraper
from ats_scrapers.scrapers.neogov import NeogovScraper
from ats_scrapers.scrapers.ninehire import NinehireScraper
from ats_scrapers.scrapers.onapply import OnapplyScraper
from ats_scrapers.scrapers.onlyfy import OnlyfyScraper
from ats_scrapers.scrapers.oracle import OracleScraper
from ats_scrapers.scrapers.pageup import PageUpScraper
from ats_scrapers.scrapers.pandape import PandapeScraper
from ats_scrapers.scrapers.paradox import ParadoxScraper
from ats_scrapers.scrapers.paradox_olivia import ParadoxOliviaScraper
from ats_scrapers.scrapers.paycom import PaycomScraper
from ats_scrapers.scrapers.paycor import PaycorScraper
from ats_scrapers.scrapers.paylocity import PaylocityScraper
from ats_scrapers.scrapers.peopleadmin import PeopleAdminScraper
from ats_scrapers.scrapers.personio import PersonioScraper
from ats_scrapers.scrapers.phenom import PhenomScraper
from ats_scrapers.scrapers.pingan import PingAnScraper
from ats_scrapers.scrapers.pinpoint import PinpointScraper
from ats_scrapers.scrapers.programathor import ProgramathorScraper
from ats_scrapers.scrapers.quickin import QuickinScraper
from ats_scrapers.scrapers.reachmee import ReachMeeScraper
from ats_scrapers.scrapers.recruitee import RecruiteeScraper
from ats_scrapers.scrapers.recruiterbox import RecruiterboxScraper
from ats_scrapers.scrapers.recruiterflow import RecruiterflowScraper
from ats_scrapers.scrapers.refline import ReflineScraper
from ats_scrapers.scrapers.remoteok import RemoteOKScraper
from ats_scrapers.scrapers.rexx import RexxScraper
from ats_scrapers.scrapers.rippling import RipplingScraper
from ats_scrapers.scrapers.seek import SeekScraper
from ats_scrapers.scrapers.shopify import ShopifyScraper
from ats_scrapers.scrapers.smartrecruiters import SmartRecruitersScraper
from ats_scrapers.scrapers.softgarden import SoftgardenScraper
from ats_scrapers.scrapers.solides import SolidesScraper
from ats_scrapers.scrapers.successfactors import SuccessFactorsScraper
from ats_scrapers.scrapers.taiwanjobs import TaiwanJobsScraper
from ats_scrapers.scrapers.talentbrew import TalentBrewScraper
from ats_scrapers.scrapers.talentio import TalentioScraper
from ats_scrapers.scrapers.talentsoft import TalentsoftScraper
from ats_scrapers.scrapers.taleo import TaleoScraper
from ats_scrapers.scrapers.taleo_enterprise import TaleoEnterpriseScraper
from ats_scrapers.scrapers.teaching_vacancies import TeachingVacanciesScraper
from ats_scrapers.scrapers.teamtailor import TeamtailorScraper
from ats_scrapers.scrapers.tesla import TeslaScraper
from ats_scrapers.scrapers.thehub import TheHubScraper
from ats_scrapers.scrapers.tiktok import TikTokScraper
from ats_scrapers.scrapers.traffit import TraffitScraper
from ats_scrapers.scrapers.uber import UberScraper
from ats_scrapers.scrapers.ukg import UKGProScraper
from ats_scrapers.scrapers.usajobs import USAJobsScraper
from ats_scrapers.scrapers.varbi import VarbiScraper
from ats_scrapers.scrapers.wanted import WantedScraper
from ats_scrapers.scrapers.wantedly import WantedlyScraper
from ats_scrapers.scrapers.welcometothejungle import WTTJScraper
from ats_scrapers.scrapers.wellfound import WellfoundScraper
from ats_scrapers.scrapers.weworkremotely import WeWorkRemotelyScraper
from ats_scrapers.scrapers.wintalent import WinTalentScraper
from ats_scrapers.scrapers.workable import WorkableScraper
from ats_scrapers.scrapers.workable_feed import WorkableFeedScraper
from ats_scrapers.scrapers.workable_marketplace import WorkableMarketplaceScraper
from ats_scrapers.scrapers.workday import WorkdayScraper
from ats_scrapers.scrapers.ycombinator import YCombinatorScraper
from ats_scrapers.scrapers.zoho_recruit import ZohoRecruitScraper

__all__ = [
    "ADPWorkforceNowScraper",
    "AmazonScraper",
    "AppleScraper",
    "AppliTrackScraper",
    "ApplicantProScraper",
    "ApplicantStackScraper",
    "ApploiScraper",
    "ArbetsformedlingenScraper",
    "AshbyScraper",
    "AvatureScraper",
    "BambooHRScraper",
    "BaseScraper",
    "BeisenLegacyScraper",
    "BeisenScraper",
    "BendingSpoonsScraper",
    "BetterteamScraper",
    "BiteScraper",
    "BizneoScraper",
    "BrassRingScraper",
    "BreezyScraper",
    "BrighterMondayScraper",
    "BuiltInScraper",
    "BundesagenturScraper",
    "BytedanceScraper",
    "CareerPlugScraper",
    "CareerSiteScraper",
    "CatsOneScraper",
    "ClearCompanyScraper",
    "ComeetScraper",
    "CompleoScraper",
    "ConcludisScraper",
    "CornerstoneScraper",
    "CovetoScraper",
    "CrelateScraper",
    "DarwinboxScraper",
    "DayforceScraper",
    "DvinciScraper",
    "EasyCruitScraper",
    "EdJoinScraper",
    "EightfoldScraper",
    "EmploiticScraper",
    "EmplyScraper",
    "EployScraper",
    "EuresScraper",
    "FactorialScraper",
    "FeishuHireScraper",
    "GemScraper",
    "GetOnBrdScraper",
    "GoogleScraper",
    "Gr8PeopleScraper",
    "GreenhouseScraper",
    "GreetingScraper",
    "GupyScraper",
    "GustoScraper",
    "HarriScraper",
    "HerpScraper",
    "HigherMeScraper",
    "HireTrueScraper",
    "HireologyScraper",
    "HiringThingScraper",
    "HomerunScraper",
    "HrmosScraper",
    "InfoJobsSpainScraper",
    "IsolvedHireScraper",
    "JDScraper",
    "JazzHRScraper",
    "JibeScraper",
    "JobBankCAScraper",
    "JobScoreScraper",
    "JobbermanScraper",
    "JobsChScraper",
    "JobsCzScraper",
    "JobtoolzScraper",
    "JobviteScraper",
    "JoinComScraper",
    "KallidusScraper",
    "KekaScraper",
    "LeverScraper",
    "MagnitScraper",
    "ManatalScraper",
    "ManfredScraper",
    "MercorScraper",
    "MetaScraper",
    "MokaScraper",
    "MyCareersFutureScraper",
    "NeogovScraper",
    "NinehireScraper",
    "OnapplyScraper",
    "OnlyfyScraper",
    "OracleScraper",
    "PageUpScraper",
    "PandapeScraper",
    "ParadoxOliviaScraper",
    "ParadoxScraper",
    "PaycomScraper",
    "PaycorScraper",
    "PaylocityScraper",
    "PeopleAdminScraper",
    "PersonioScraper",
    "PhenomScraper",
    "PingAnScraper",
    "PinpointScraper",
    "ProgramathorScraper",
    "QuickinScraper",
    "ReachMeeScraper",
    "RecruiteeScraper",
    "RecruiterboxScraper",
    "RecruiterflowScraper",
    "ReflineScraper",
    "RemoteOKScraper",
    "RexxScraper",
    "RipplingScraper",
    "ScraperRegistry",
    "SeekScraper",
    "ShopifyScraper",
    "SmartRecruitersScraper",
    "SoftgardenScraper",
    "SolidesScraper",
    "SuccessFactorsScraper",
    "TaiwanJobsScraper",
    "TalentBrewScraper",
    "TalentioScraper",
    "TalentsoftScraper",
    "TaleoEnterpriseScraper",
    "TaleoScraper",
    "TeachingVacanciesScraper",
    "TeamtailorScraper",
    "TeslaScraper",
    "TheHubScraper",
    "TikTokScraper",
    "TraffitScraper",
    "UKGProScraper",
    "USAJobsScraper",
    "UberScraper",
    "VarbiScraper",
    "WTTJScraper",
    "WantedScraper",
    "WantedlyScraper",
    "WeWorkRemotelyScraper",
    "WellfoundScraper",
    "WinTalentScraper",
    "WorkableFeedScraper",
    "WorkableMarketplaceScraper",
    "WorkableScraper",
    "WorkdayScraper",
    "YCombinatorScraper",
    "ZohoRecruitScraper",
    "get_scraper",
    "iCIMSScraper",
]
