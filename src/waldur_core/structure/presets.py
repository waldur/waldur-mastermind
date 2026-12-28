from typing import NotRequired, TypedDict

from django.db import transaction


class ScienceDomainPreset(TypedDict):
    label: str
    description: str
    # Code -> (name, [(sub-domain code, sub-domain name), ...])
    domains: dict[str, tuple[str, list[tuple[str, str]]]]
    domain_descriptions: NotRequired[dict[str, str]]


SCIENCE_DOMAIN_PRESETS: dict[str, ScienceDomainPreset] = {
    "cscs": {
        "label": "CSCS Science Domains",
        "description": "7 domains, 24 sub-domains (Swiss National Supercomputing Centre)",
        "domains": {
            "1": (
                "Physics",
                [
                    ("1.1", "Astrophysics & Cosmology"),
                    ("1.2", "Plasma Physics"),
                    ("1.3", "Others"),
                ],
            ),
            "2": (
                "Chemistry & Materials",
                [
                    ("2.1", "Chemical Sciences"),
                    ("2.2", "Nanoscience"),
                    ("2.3", "Materials Science"),
                    ("2.4", "Condensed Matter Physics"),
                    ("2.5", "Others"),
                ],
            ),
            "3": (
                "Earth & Environmental Science",
                [
                    ("3.1", "Geoscience"),
                    ("3.2", "Climate"),
                    ("3.3", "Others"),
                ],
            ),
            "4": (
                "Life Science",
                [
                    ("4.1", "Biological Sciences"),
                    ("4.2", "Molecular Biophysics"),
                    ("4.3", "Biomedical Engineering"),
                    ("4.4", "Bioinformatics"),
                    ("4.5", "Neuroscience"),
                    ("4.6", "Others"),
                ],
            ),
            "5": (
                "Mechanics & Engineering",
                [
                    ("5.1", "Fluid Dynamics"),
                    ("5.2", "Mechanical Engineering"),
                    ("5.3", "Others"),
                ],
            ),
            "6": (
                "Computer Science",
                [
                    ("6.1", "Applied Mathematics"),
                    ("6.2", "Computer Science"),
                    ("6.3", "Others"),
                ],
            ),
            "7": (
                "Others",
                [
                    ("7.1", "Others"),
                ],
            ),
        },
    },
    "oecd_fos_2007": {
        "label": "OECD Fields of Science 2007",
        "description": "6 domains, 43 sub-domains (OECD Fields of Science and Technology classification)",
        "domains": {
            "1": (
                "Natural Sciences",
                [
                    ("1.1", "Mathematics"),
                    ("1.2", "Computer and information sciences"),
                    ("1.3", "Physical sciences"),
                    ("1.4", "Chemical sciences"),
                    ("1.5", "Earth and related environmental sciences"),
                    ("1.6", "Biological sciences"),
                    ("1.7", "Other natural sciences"),
                ],
            ),
            "2": (
                "Engineering and Technology",
                [
                    ("2.1", "Civil engineering"),
                    (
                        "2.2",
                        "Electrical engineering, electronic engineering, information engineering",
                    ),
                    ("2.3", "Mechanical engineering"),
                    ("2.4", "Chemical engineering"),
                    ("2.5", "Materials engineering"),
                    ("2.6", "Medical engineering"),
                    ("2.7", "Environmental engineering"),
                    ("2.8", "Systems engineering"),
                    ("2.9", "Environmental biotechnology"),
                    ("2.10", "Industrial biotechnology"),
                    ("2.11", "Nano technology"),
                    ("2.12", "Other engineering and technologies"),
                ],
            ),
            "3": (
                "Medical and Health Sciences",
                [
                    ("3.1", "Basic medicine"),
                    ("3.2", "Clinical medicine"),
                    ("3.3", "Health sciences"),
                    ("3.4", "Health biotechnology"),
                    ("3.5", "Other medical sciences"),
                ],
            ),
            "4": (
                "Agricultural and Veterinary Sciences",
                [
                    ("4.1", "Agriculture, forestry, and fisheries"),
                    ("4.2", "Animal and dairy science"),
                    ("4.3", "Veterinary science"),
                    ("4.4", "Agricultural biotechnology"),
                    ("4.5", "Other agricultural sciences"),
                ],
            ),
            "5": (
                "Social Sciences",
                [
                    ("5.1", "Psychology"),
                    ("5.2", "Economics and business"),
                    ("5.3", "Educational sciences"),
                    ("5.4", "Sociology"),
                    ("5.5", "Law"),
                    ("5.6", "Political science"),
                    ("5.7", "Social and economic geography"),
                    ("5.8", "Media and communications"),
                    ("5.9", "Other social sciences"),
                ],
            ),
            "6": (
                "Humanities and the Arts",
                [
                    ("6.1", "History and archaeology"),
                    ("6.2", "Languages and literature"),
                    ("6.3", "Philosophy, ethics and religion"),
                    ("6.4", "Arts (arts, history of arts, performing arts, music)"),
                    ("6.5", "Other humanities"),
                ],
            ),
        },
    },
    # The ERC evaluation panels as domains and their keywords as sub-domains,
    # codes kept, transcribed from "ERC evaluation panels and keywords"
    # (Annex 4.1 of the Information for Applicants to the Starting and
    # Consolidator Grant 2027 Calls, version 11.0, 22.07.2026):
    # https://ec.europa.eu/info/funding-tenders/opportunities/docs/2021-2027/horizon/guidance/information-for-applicants_he-erc-stg-cog_en.pdf
    # The panel titles match Annex 1 of the ERC Work Programme 2027.
    "erc": {
        "label": "ERC Panels 2027",
        "description": "28 domains, 403 sub-domains (European Research Council evaluation panels and keywords for the 2027 calls)",
        # Each panel's scope, the line under its title in the same annex.
        "domain_descriptions": {
            "PE1": (
                "All areas of mathematics, pure and applied, plus mathematical foundations of computer science, mathematical physics and statistics"
            ),
            "PE2": (
                "Particle, nuclear, plasma, atomic, molecular, gas, and optical physics"
            ),
            "PE3": (
                "Structure, electronic properties, fluids, nanosciences, biological physics"
            ),
            "PE4": (
                "Analytical chemistry, chemical theory, physical chemistry/chemical physics"
            ),
            "PE5": (
                "New materials and new synthetic approaches, structure-properties relations, solid state chemistry, molecular architecture, organic chemistry"
            ),
            "PE6": (
                "Theoretical and experimental computer science, information processing, intelligent systems"
            ),
            "PE7": (
                "Electrical, electronic, communication, optical and systems engineering"
            ),
            "PE8": (
                "Product and process design, chemical, civil, environmental, mechanical, vehicle engineering, energy processes and relevant computational methods"
            ),
            "PE9": (
                "Astro-physics/-chemistry/-biology; solar system; planetary systems; stellar, galactic and extragalactic astronomy; cosmology; space sciences; astronomical instrumentation and data"
            ),
            "PE10": (
                "Physical geography, geology, geophysics, atmospheric sciences, oceanography, climatology, cryology, ecology, global environmental change, biogeochemical cycles, natural resources management"
            ),
            "PE11": (
                "Advanced materials development: performance enhancement, modelling, large-scale preparation, modification, tailoring, optimisation, novel and combined use of materials, etc."
            ),
            "LS1": (
                "For all organisms: Molecular biology, biochemistry, structural biology, molecular biophysics, synthetic and chemical biology, drug design, innovative methods and modelling"
            ),
            "LS2": (
                "For all organisms: Genetics, epigenetics, genomics and other ‘omics studies, bioinformatics, systems biology, genetic diseases, gene editing, innovative methods and modelling, ‘omics for personalised medicine"
            ),
            "LS3": (
                "For all organisms: Structure and function of the cell, cell-cell communication, embryogenesis, tissue differentiation, organogenesis, growth, development, evolution of development, organoids, stem cells, regeneration, therapeutic approaches"
            ),
            "LS4": (
                "Organ and tissue physiology, comparative physiology, physiology of ageing, pathophysiology, inter-organ and tissue communication, endocrinology, nutrition, metabolism, interaction with the microbiome, non-communicable diseases including cancer (and except disorders of the nervous system and immunity-related diseases)"
            ),
            "LS5": (
                "Nervous system development, homeostasis and ageing, nervous system function and dysfunction, systems neuroscience and modelling, biological basis of cognitive processes and of behaviour, neurological and mental disorders – In humans and all other organisms"
            ),
            "LS6": (
                "The immune system, related disorders and their mechanisms, biology of infectious agents and infection, biological basis of prevention and treatment of infectious diseases, innovative immunological tools and approaches, including therapies"
            ),
            "LS7": (
                "Medical technologies and tools for prevention, diagnosis and treatment of human diseases, therapeutic approaches and interventions, pharmacology, preventative medicine, epidemiology and public health, digital medicine"
            ),
            "LS8": (
                "For all organisms: Ecology, biodiversity, environmental change, evolutionary biology, behavioural ecology, microbial ecology, marine biology, ecophysiology, theoretical developments and modelling"
            ),
            "LS9": (
                "Biotechnology using all organisms, biotechnology for environment and food applications, applied plant and animal sciences, bioengineering and synthetic biology, biomass and biofuels, biohazards"
            ),
            "SH1": "Economics, finance, management",
            "SH2": "Political science, international relations, law",
            "SH3": (
                "Sociology, social psychology, education sciences, communication studies"
            ),
            "SH4": "Cognitive science, psychology, linguistics",
            "SH5": "Literary studies, literature, philosophy",
            "SH6": "Archaeology and history",
            "SH7": (
                "Human geography, demography, health, sustainability science, territorial planning, spatial analysis"
            ),
            "SH8": "Anthropology, studies of cultures and the arts",
        },
        "domains": {
            "PE1": (
                "Mathematics",
                [
                    ("PE1_1", "Logic and foundations"),
                    ("PE1_2", "Algebra"),
                    ("PE1_3", "Number theory"),
                    ("PE1_4", "Algebraic and complex geometry"),
                    ("PE1_5", "Differential geometry, global analysis and Lie theory"),
                    (
                        "PE1_6",
                        "Topology, algebraic topology, topological data analysis",
                    ),
                    ("PE1_7", "Analysis and functional analysis"),
                    ("PE1_8", "Dynamical systems and ordinary differential equations"),
                    ("PE1_9", "Partial differential equations"),
                    ("PE1_10", "Mathematical physics"),
                    ("PE1_11", "Probability"),
                    ("PE1_12", "Discrete mathematics and combinatorics"),
                    (
                        "PE1_13",
                        "Mathematics of computer and data science, and of artificial intelligence",
                    ),
                    ("PE1_14", "Numerical analysis and scientific computing"),
                    ("PE1_15", "Control theory, optimisation and operational research"),
                    (
                        "PE1_16",
                        "Mathematical statistics, generic statistical methodology and modelling",
                    ),
                    (
                        "PE1_17",
                        "Mathematics in sciences – mathematics in biology and other science fields",
                    ),
                    ("PE1_18", "Mathematics for industrial and societal challenges"),
                ],
            ),
            "PE2": (
                "Fundamental Constituents of Matter",
                [
                    ("PE2_1", "Theory of fundamental interactions"),
                    ("PE2_2", "Phenomenology of fundamental interactions"),
                    ("PE2_3", "Experimental particle physics with accelerators"),
                    ("PE2_4", "Experimental particle physics without accelerators"),
                    (
                        "PE2_5",
                        "Classical and quantum physics of gravitational interactions",
                    ),
                    ("PE2_6", "Nuclear, hadron and heavy ion physics"),
                    ("PE2_7", "Nuclear and particle astrophysics"),
                    ("PE2_8", "Gas and plasma physics"),
                    ("PE2_9", "Electromagnetism"),
                    ("PE2_10", "Atomic, molecular physics"),
                    ("PE2_11", "Ultra-cold atoms and molecules"),
                    ("PE2_12", "Optics, non-linear optics and nano-optics"),
                    ("PE2_13", "Quantum optics and quantum information"),
                    ("PE2_14", "Lasers, ultra-short lasers and laser physics"),
                    ("PE2_15", "Thermodynamics"),
                    ("PE2_16", "Non-linear physics"),
                    ("PE2_17", "Metrology and measurement"),
                    (
                        "PE2_18",
                        "Equilibrium and non-equilibrium statistical mechanics: steady states and dynamics",
                    ),
                ],
            ),
            "PE3": (
                "Condensed Matter Physics",
                [
                    (
                        "PE3_1",
                        "Structure of solids, material growth and characterisation",
                    ),
                    (
                        "PE3_2",
                        "Mechanical and acoustical properties of condensed matter, lattice dynamics",
                    ),
                    ("PE3_3", "Transport properties of condensed matter"),
                    (
                        "PE3_4",
                        "Electronic properties of materials, surfaces, interfaces, nanostructures",
                    ),
                    ("PE3_5", "Physical properties of semiconductors and insulators"),
                    (
                        "PE3_6",
                        "Macroscopic quantum phenomena, e.g. superconductivity, superfluidity, quantum Hall effect",
                    ),
                    ("PE3_7", "Spintronics"),
                    ("PE3_8", "Magnetism and strongly correlated systems"),
                    (
                        "PE3_9",
                        "Condensed matter – beam interactions (photons, electrons, etc.)",
                    ),
                    (
                        "PE3_10",
                        "Nanophysics, e.g. nanoelectronics, nanophotonics, nanomagnetism, nanoelectromechanics",
                    ),
                    (
                        "PE3_11",
                        "Mesoscopic quantum physics and solid-state quantum technologies",
                    ),
                    ("PE3_12", "Molecular electronics"),
                    (
                        "PE3_13",
                        "Structure and dynamics of disordered systems, e.g. soft matter (gels, colloids, liquid crystals), granular matter, liquids, glasses, defects",
                    ),
                    ("PE3_14", "Fluid dynamics (physics)"),
                    (
                        "PE3_15",
                        "Statistical physics: phase transitions, condensed matter systems, models of complex systems, interdisciplinary applications",
                    ),
                    ("PE3_16", "Physics of biological systems"),
                ],
            ),
            "PE4": (
                "Physical and Analytical Chemical Sciences",
                [
                    ("PE4_1", "Physical chemistry"),
                    ("PE4_2", "Spectroscopic and spectrometric techniques"),
                    ("PE4_3", "Molecular architecture and Structure"),
                    ("PE4_4", "Surface science and nanostructures"),
                    ("PE4_5", "Analytical chemistry"),
                    ("PE4_6", "Chemical physics"),
                    ("PE4_7", "Chemical instrumentation"),
                    (
                        "PE4_8",
                        "Electrochemistry, electrodialysis, microfluidics, sensors",
                    ),
                    ("PE4_9", "Method development in chemistry"),
                    ("PE4_10", "Heterogeneous catalysis"),
                    ("PE4_11", "Physical chemistry of biological systems"),
                    (
                        "PE4_12",
                        "Chemical reactions: mechanisms, dynamics, kinetics and catalytic reactions",
                    ),
                    ("PE4_13", "Theoretical and computational chemistry"),
                    ("PE4_14", "Radiation and Nuclear chemistry"),
                    ("PE4_15", "Photochemistry"),
                    ("PE4_16", "Corrosion"),
                    ("PE4_17", "Characterisation methods of materials"),
                    ("PE4_18", "Environment chemistry"),
                ],
            ),
            "PE5": (
                "Synthetic Chemistry and Materials",
                [
                    ("PE5_1", "Structural properties of materials"),
                    ("PE5_2", "Solid state materials chemistry"),
                    ("PE5_3", "Surface modification"),
                    ("PE5_4", "Thin films"),
                    ("PE5_5", "Ionic liquids"),
                    (
                        "PE5_6",
                        "New materials: oxides, alloys, composite, organic-inorganic hybrid, nanoparticles",
                    ),
                    ("PE5_7", "Biomaterials synthesis"),
                    (
                        "PE5_8",
                        "Intelligent materials synthesis – self assembled materials",
                    ),
                    ("PE5_9", "Coordination chemistry"),
                    ("PE5_10", "Colloid chemistry"),
                    ("PE5_11", "Biological chemistry and chemical biology"),
                    ("PE5_12", "Chemistry of condensed matter"),
                    ("PE5_13", "Homogeneous catalysis"),
                    ("PE5_14", "Macromolecular chemistry"),
                    ("PE5_15", "Polymer chemistry"),
                    ("PE5_16", "Supramolecular chemistry"),
                    ("PE5_17", "Organic chemistry"),
                    ("PE5_18", "Medicinal chemistry"),
                ],
            ),
            "PE6": (
                "Computer Science and Informatics",
                [
                    (
                        "PE6_1",
                        "Computer architecture, high-performance computing, real-time and embedded systems",
                    ),
                    (
                        "PE6_2",
                        "Operating and distributed systems, computer networks and performance evaluation, mobile computing",
                    ),
                    ("PE6_3", "Software engineering, programming languages"),
                    (
                        "PE6_4",
                        "Theory of computation, semantics of computation, formal methods",
                    ),
                    (
                        "PE6_5",
                        "Algorithms, complexity theory, algorithmic game theory and computational economics",
                    ),
                    ("PE6_6", "Security, privacy, cryptology"),
                    (
                        "PE6_7",
                        "Databases, web and information systems, information retrieval",
                    ),
                    (
                        "PE6_8",
                        "Artificial intelligence, autonomous agents, knowledge representation",
                    ),
                    (
                        "PE6_9",
                        "Machine learning, statistical data processing, computing with artificial neural networks",
                    ),
                    (
                        "PE6_10",
                        "Natural language processing, large language and other foundation models",
                    ),
                    ("PE6_11", "Computer vision, computer graphics, visualization"),
                    (
                        "PE6_12",
                        "Human computer interaction, multimedia and virtual reality, computer games",
                    ),
                    (
                        "PE6_13",
                        "Numerical and scientific computing, computational modelling and simulation methods, bioinformatics",
                    ),
                    (
                        "PE6_14",
                        "New computational paradigms, quantum computing, bio-inspired computing",
                    ),
                ],
            ),
            "PE7": (
                "Systems and Communication Engineering",
                [
                    ("PE7_1", "Control engineering"),
                    (
                        "PE7_2",
                        "Electrical engineering: power components and/or systems",
                    ),
                    ("PE7_3", "Simulation engineering and modelling"),
                    ("PE7_4", "(Micro- and nano-) systems engineering"),
                    (
                        "PE7_5",
                        "(Micro- and nano-) electronic, optoelectronic and photonic components",
                    ),
                    (
                        "PE7_6",
                        "Communication systems, wireless technology, high-frequency technology",
                    ),
                    ("PE7_7", "Signal processing"),
                    (
                        "PE7_8",
                        "Networks, e.g. communication networks and nodes, Internet of Things, sensor networks, networks of robots",
                    ),
                    ("PE7_9", "Human-machine interfaces"),
                    ("PE7_10", "Robotics"),
                    (
                        "PE7_11",
                        "Components and systems for applications (in e.g. medicine, biology, environment)",
                    ),
                    (
                        "PE7_12",
                        "Electrical energy production, distribution, applications",
                    ),
                ],
            ),
            "PE8": (
                "Products and Processes Engineering",
                [
                    ("PE8_1", "Aerospace engineering"),
                    ("PE8_2", "Chemical engineering, technical chemistry"),
                    (
                        "PE8_3",
                        "Civil engineering, architecture, offshore construction, lightweight construction, geotechnics",
                    ),
                    ("PE8_4", "Computational engineering"),
                    ("PE8_5", "Fluid mechanics"),
                    ("PE8_6", "Energy processes engineering"),
                    ("PE8_7", "Mechanical engineering"),
                    (
                        "PE8_8",
                        "Propulsion engineering, e.g. hydraulic, turbo, piston, hybrid engines",
                    ),
                    ("PE8_9", "Production technology, process engineering"),
                    ("PE8_10", "Manufacturing engineering and industrial design"),
                    # Officially: "waste and water treatment"; shortened to fit
                    # the 150 characters a name holds.
                    (
                        "PE8_11",
                        "Environmental engineering, e.g. sustainable design, waste/water treatment, recycling, regeneration or recovery of compounds, carbon capture & storage",
                    ),
                    ("PE8_12", "Naval/marine engineering"),
                    (
                        "PE8_13",
                        "Automotive and rail engineering; multi-/inter-modal transport engineering",
                    ),
                    ("PE8_14", "Heat and mass transfer engineering"),
                ],
            ),
            "PE9": (
                "Universe Sciences",
                [
                    ("PE9_1", "Solar physics – the Sun and the heliosphere"),
                    ("PE9_2", "Solar system science"),
                    (
                        "PE9_3",
                        "Exoplanetary science, formation and characterization of extrasolar planets",
                    ),
                    ("PE9_4", "Astrochemistry and astrobiology"),
                    ("PE9_5", "Interstellar medium and star formation"),
                    ("PE9_6", "Stars – stellar physics, stellar systems"),
                    ("PE9_7", "The Milky Way"),
                    ("PE9_8", "Galaxies – formation, evolution, clusters"),
                    (
                        "PE9_9",
                        "Cosmology and large-scale structure, dark matter, dark energy",
                    ),
                    ("PE9_10", "Relativistic astrophysics and compact objects"),
                    (
                        "PE9_11",
                        "Gravitational wave astrophysics and multimessenger astronomy",
                    ),
                    ("PE9_12", "High-energy and particle astronomy"),
                    (
                        "PE9_13",
                        "Astronomical instrumentation, e.g. telescopes, detectors, techniques",
                    ),
                    (
                        "PE9_14",
                        "Analysis and archiving of astronomical data, and use of AI in astronomy",
                    ),
                ],
            ),
            "PE10": (
                "Earth System Science",
                [
                    (
                        "PE10_1",
                        "Atmospheric chemistry, atmospheric composition, air pollution",
                    ),
                    ("PE10_2", "Meteorology, atmospheric physics and dynamics"),
                    ("PE10_3", "Climatology and climate change"),
                    ("PE10_4", "Terrestrial ecology, land cover change"),
                    ("PE10_5", "Geology, tectonics, volcanology"),
                    ("PE10_6", "Palaeoclimatology, palaeoecology"),
                    ("PE10_7", "Physics of earth’s interior, seismology, geodynamics"),
                    (
                        "PE10_8",
                        "Oceanography (physical, chemical, biological, geological)",
                    ),
                    (
                        "PE10_9",
                        "Biogeochemistry, biogeochemical cycles, environmental chemistry",
                    ),
                    (
                        "PE10_10",
                        "Mineralogy, petrology, igneous petrology, metamorphic petrology",
                    ),
                    (
                        "PE10_11",
                        "Geochemistry, cosmochemistry, crystal chemistry, isotope geochemistry, thermodynamics",
                    ),
                    (
                        "PE10_12",
                        "Sedimentology, soil science, palaeontology, earth evolution",
                    ),
                    ("PE10_13", "Physical geography, geomorphology"),
                    ("PE10_14", "Earth observations from space/remote sensing"),
                    ("PE10_15", "Geomagnetism, palaeomagnetism"),
                    ("PE10_16", "Ozone, upper atmosphere, ionosphere"),
                    (
                        "PE10_17",
                        "Hydrology, hydrogeology, engineering and environmental geology, water and soil pollution",
                    ),
                    (
                        "PE10_18",
                        "Cryosphere, dynamics of snow and ice cover, sea ice, permafrosts and ice sheets",
                    ),
                    ("PE10_19", "Planetary geology and geophysics"),
                    ("PE10_20", "Geohazards"),
                    ("PE10_21", "Earth system modelling and interactions"),
                ],
            ),
            "PE11": (
                "Materials Engineering",
                [
                    (
                        "PE11_1",
                        "Engineering of biomaterials, biomimetic, bioinspired and bio-enabled materials",
                    ),
                    ("PE11_2", "Engineering of metals and alloys"),
                    ("PE11_3", "Engineering of ceramics and glasses"),
                    ("PE11_4", "Engineering of polymers and plastics"),
                    ("PE11_5", "Engineering of composites and hybrid materials"),
                    ("PE11_6", "Engineering of carbon materials"),
                    ("PE11_7", "Engineering of metal oxides"),
                    (
                        "PE11_8",
                        "Engineering of alternative established or emergent materials",
                    ),
                    (
                        "PE11_9",
                        "Nanomaterials engineering, e.g. nanoparticles, nanoporous materials, 1D & 2D nanomaterials",
                    ),
                    (
                        "PE11_10",
                        "Soft materials engineering, e.g. gels, foams, colloids",
                    ),
                    (
                        "PE11_11",
                        "Porous materials engineering, e.g. covalent-organic, metal-organic, porous aromatic frameworks",
                    ),
                    ("PE11_12", "Semi-conducting and magnetic materials engineering"),
                    ("PE11_13", "Metamaterials engineering"),
                    ("PE11_14", "Computational methods for materials engineering"),
                ],
            ),
            "LS1": (
                "Molecules of Life: Biological Mechanisms, Structures and Functions",
                [
                    (
                        "LS1_1",
                        "Macromolecular complexes including interactions involving nucleic acids, proteins, lipids and carbohydrates",
                    ),
                    ("LS1_2", "Biochemistry"),
                    ("LS1_3", "DNA and RNA biology"),
                    ("LS1_4", "Protein biology"),
                    ("LS1_5", "Lipid biology"),
                    ("LS1_6", "Glycobiology"),
                    ("LS1_7", "Molecular biophysics, biomechanics, bioenergetics"),
                    ("LS1_8", "Structural biology"),
                    ("LS1_9", "Molecular mechanisms of signalling processes"),
                    ("LS1_10", "Synthetic biology"),
                    ("LS1_11", "Chemical biology"),
                    ("LS1_12", "Protein design"),
                    ("LS1_13", "Early translational research and drug design"),
                    (
                        "LS1_14",
                        "Innovative methods and modelling in molecular, structural and synthetic biology",
                    ),
                ],
            ),
            "LS2": (
                "Integrative Biology: from Genes and Genomes to Systems",
                [
                    ("LS2_1", "Genetics"),
                    ("LS2_2", "Gene editing"),
                    ("LS2_3", "Epigenetics"),
                    ("LS2_4", "Gene regulation"),
                    ("LS2_5", "Genomics"),
                    ("LS2_6", "Metagenomics"),
                    ("LS2_7", "Transcriptomics"),
                    ("LS2_8", "Proteomics"),
                    ("LS2_9", "Metabolomics"),
                    ("LS2_10", "Glycomics/Lipidomics"),
                    ("LS2_11", "Bioinformatics and computational biology"),
                    ("LS2_12", "Biostatistics"),
                    ("LS2_13", "Systems biology"),
                    ("LS2_14", "Genetic diseases"),
                    ("LS2_15", "Integrative biology for personalised medicine"),
                    (
                        "LS2_16",
                        "Innovative methods and modelling in integrative biology",
                    ),
                ],
            ),
            "LS3": (
                "Cell Biology, Development, Stem Cells and Regeneration",
                [
                    ("LS3_1", "Cell cycle, cell division and growth"),
                    ("LS3_2", "Cell senescence, cell death, autophagy, cell ageing"),
                    (
                        "LS3_3",
                        "Cell behaviour, including control of cell shape, cell migration",
                    ),
                    (
                        "LS3_4",
                        "Cell junctions, cell adhesion, the extracellular matrix, cell communication",
                    ),
                    (
                        "LS3_5",
                        "Cell signalling and signal transduction, exosome biology",
                    ),
                    ("LS3_6", "Organelle biology and trafficking"),
                    ("LS3_7", "Mechanobiology of cells, tissues and organs"),
                    ("LS3_8", "Embryogenesis, pattern formation, morphogenesis"),
                    ("LS3_9", "Cell differentiation, formation of tissues and organs"),
                    ("LS3_10", "Developmental genetics"),
                    ("LS3_11", "Evolution of developmental strategies"),
                    ("LS3_12", "Organoids"),
                    ("LS3_13", "Stem cells"),
                    ("LS3_14", "Regeneration"),
                    (
                        "LS3_15",
                        "Development of cell-based therapeutic approaches for tissue regeneration",
                    ),
                    ("LS3_16", "Functional imaging of cells and tissues"),
                    (
                        "LS3_17",
                        "Theoretical modelling in cellular, developmental and regenerative biology",
                    ),
                ],
            ),
            "LS4": (
                "Physiology in Health, Disease and Ageing",
                [
                    ("LS4_1", "Organ and tissue physiology and pathophysiology"),
                    ("LS4_2", "Comparative physiology"),
                    ("LS4_3", "Physiology of ageing"),
                    ("LS4_4", "Endocrinology"),
                    (
                        "LS4_5",
                        "Non-hormonal mechanisms of inter-organ and tissue communication",
                    ),
                    ("LS4_6", "Microbiome and host physiology"),
                    ("LS4_7", "Nutrition and exercise physiology"),
                    (
                        "LS4_8",
                        "Impact of stress (including environmental stress) on physiology",
                    ),
                    (
                        "LS4_9",
                        "Metabolism and metabolic disorders, including diabetes and obesity",
                    ),
                    ("LS4_10", "The cardiovascular system and cardiovascular diseases"),
                    ("LS4_11", "Haematopoiesis and blood diseases"),
                    ("LS4_12", "Cancer"),
                    (
                        "LS4_13",
                        "Other non-communicable diseases (except disorders of the nervous system and immunity-related diseases)",
                    ),
                ],
            ),
            "LS5": (
                "Neuroscience and Disorders of the Nervous System",
                [
                    ("LS5_1", "Neuronal cells"),
                    ("LS5_2", "Glial cells and neuronal-glial communication"),
                    ("LS5_3", "Neural development and related disorders"),
                    ("LS5_4", "Neural stem cells"),
                    ("LS5_5", "Neural networks and plasticity"),
                    ("LS5_6", "Neurovascular biology and blood-brain barrier"),
                    (
                        "LS5_7",
                        "Sensory systems, sensation and perception, including pain",
                    ),
                    (
                        "LS5_8",
                        "Neural basis of behaviour (e.g. sleep, consciousness, addiction)",
                    ),
                    (
                        "LS5_9",
                        "Neural basis of cognition (e.g. learning, memory, attention, emotions, speech)",
                    ),
                    ("LS5_10", "Ageing of the nervous system"),
                    ("LS5_11", "Neurological and neurodegenerative disorders"),
                    ("LS5_12", "Mental disorders"),
                    ("LS5_13", "Nervous system injuries and trauma, stroke"),
                    ("LS5_14", "Repair and regeneration of the nervous system"),
                    ("LS5_15", "Neuroimmunology, neuroinflammation"),
                    (
                        "LS5_16",
                        "Systems and computational neuroscience (e.g. modelling, simulation, brain oscillations, connectomics)",
                    ),
                    ("LS5_17", "Imaging in neuroscience"),
                    ("LS5_18", "Innovative methods and tools for neuroscience"),
                ],
            ),
            "LS6": (
                "Immunity, Infection and Immunotherapy",
                [
                    ("LS6_1", "Innate immunity"),
                    ("LS6_2", "Adaptive immunity"),
                    ("LS6_3", "Regulation of the immune response"),
                    ("LS6_4", "Immune-related diseases"),
                    (
                        "LS6_5",
                        "Biology of pathogens (e.g. bacteria, viruses, parasites, fungi)",
                    ),
                    ("LS6_6", "Infectious diseases"),
                    ("LS6_7", "Mechanisms of infection"),
                    (
                        "LS6_8",
                        "Biological basis of prevention and treatment of infection",
                    ),
                    ("LS6_9", "Antimicrobials, antimicrobial resistance"),
                    ("LS6_10", "Vaccine development"),
                    (
                        "LS6_11",
                        "Innovative immunological tools and approaches, including therapies",
                    ),
                ],
            ),
            "LS7": (
                "Prevention, Diagnosis and Treatment of Human Diseases",
                [
                    (
                        "LS7_1",
                        "Medical imaging for prevention, diagnosis and monitoring of diseases",
                    ),
                    (
                        "LS7_2",
                        "Medical technologies and tools (including genetic tools and biomarkers) for prevention, diagnosis, monitoring and treatment of diseases",
                    ),
                    ("LS7_3", "Nanomedicine"),
                    ("LS7_4", "Regenerative medicine"),
                    ("LS7_5", "Applied gene, cell and immune therapies"),
                    (
                        "LS7_6",
                        "Other medical therapeutic interventions, including transplantation",
                    ),
                    ("LS7_7", "Pharmacology and toxicology"),
                    (
                        "LS7_8",
                        "Effectiveness of interventions, including resistance to therapies",
                    ),
                    ("LS7_9", "Public health and epidemiology"),
                    ("LS7_10", "Preventative and prognostic medicine"),
                    ("LS7_11", "Environmental health, occupational medicine"),
                    ("LS7_12", "Health care, including care for the ageing population"),
                    ("LS7_13", "Palliative medicine"),
                    (
                        "LS7_14",
                        "Digital medicine, e-medicine, medical applications of artificial intelligence",
                    ),
                    ("LS7_15", "Medical ethics"),
                ],
            ),
            "LS8": (
                "Environmental Biology, Ecology and Evolution",
                [
                    ("LS8_1", "Ecosystem and community ecology, macroecology"),
                    ("LS8_2", "Biodiversity"),
                    ("LS8_3", "Conservation biology"),
                    (
                        "LS8_4",
                        "Population biology, population dynamics, population genetics",
                    ),
                    (
                        "LS8_5",
                        "Biological aspects of environmental change, including climate change",
                    ),
                    ("LS8_6", "Evolutionary ecology"),
                    ("LS8_7", "Evolutionary genetics"),
                    ("LS8_8", "Phylogenetics, systematics, comparative biology"),
                    ("LS8_9", "Macroevolution and paleobiology"),
                    ("LS8_10", "Ecology and evolution of species interactions"),
                    ("LS8_11", "Behavioural ecology and evolution"),
                    ("LS8_12", "Microbial ecology and evolution"),
                    ("LS8_13", "Marine biology and ecology"),
                    ("LS8_14", "Ecophysiology, from organisms to ecosystems"),
                    (
                        "LS8_15",
                        "Theoretical developments and modelling in environmental biology, ecology, and evolution",
                    ),
                ],
            ),
            "LS9": (
                "Biotechnology and Biosystems Engineering",
                [
                    ("LS9_1", "Bioengineering for synthetic and chemical biology"),
                    (
                        "LS9_2",
                        "Applied genetics, gene editing and transgenic organisms",
                    ),
                    ("LS9_3", "Bioengineering of cells, tissues, organs and organisms"),
                    ("LS9_4", "Microbial biotechnology and bioengineering"),
                    ("LS9_5", "Food biotechnology and bioengineering"),
                    ("LS9_6", "Marine biotechnology and bioengineering"),
                    ("LS9_7", "Environmental biotechnology and bioengineering"),
                    (
                        "LS9_8",
                        "Applied plant sciences, plant breeding, agroecology and soil biology",
                    ),
                    ("LS9_9", "Plant pathology and pest resistance"),
                    ("LS9_10", "Veterinary and applied animal sciences"),
                    ("LS9_11", "Biomass production and utilisation, biofuels"),
                    ("LS9_12", "Ecotoxicology, biohazards and biosafety"),
                ],
            ),
            "SH1": (
                "Individuals, Markets and Organisations",
                [
                    (
                        "SH1_1",
                        "Macroeconomics; monetary economics; economic growth, labour economics",
                    ),
                    (
                        "SH1_2",
                        "International trade; international business; spatial economics",
                    ),
                    ("SH1_3", "Development economics political economics"),
                    ("SH1_4", "Finance; financial markets"),
                    ("SH1_5", "Corporate finance; international finance"),
                    ("SH1_6", "Banking, insurance"),
                    ("SH1_7", "Accounting, asset prices, auditing"),
                    ("SH1_8", "Econometrics, game theory, decision theory"),
                    (
                        "SH1_9",
                        "Behavioural economics; experimental economics; neuro-economics",
                    ),
                    (
                        "SH1_10",
                        "Microeconomics, industrial organisation, applied microeconomics",
                    ),
                    ("SH1_11", "Innovation, research & development, entrepreneurship"),
                    (
                        "SH1_12",
                        "Management; operations management, international management",
                    ),
                    ("SH1_13", "Human resource management; organisational behaviour"),
                    ("SH1_14", "Strategy, operation research"),
                    ("SH1_15", "Marketing, consumer behaviour"),
                    (
                        "SH1_16",
                        "Quantitative economic history, economic systems, institutional economics",
                    ),
                ],
            ),
            "SH2": (
                "Institutions, Governance and Legal Systems",
                [
                    ("SH2_1", "Political systems, governance"),
                    ("SH2_2", "Democratisation and social movements"),
                    ("SH2_3", "Conflict resolution, war, peace building"),
                    ("SH2_4", "Legal studies, comparative law, law and economics"),
                    ("SH2_5", "Constitutions, human rights, international law"),
                    (
                        "SH2_6",
                        "International relations, global and transnational governance",
                    ),
                    ("SH2_7", "Humanitarian assistance and development"),
                    ("SH2_8", "Political and legal philosophy"),
                    ("SH2_9", "Digital approaches to political science and law"),
                ],
            ),
            "SH3": (
                "The Social World and Its Interactions",
                [
                    ("SH3_1", "Social structure, social mobility, social innovation"),
                    ("SH3_2", "Inequalities, discrimination, prejudice"),
                    ("SH3_3", "Gender, ethnicity, diversity, identity"),
                    ("SH3_4", "Aggression and violence, antisocial behaviour, crime"),
                    ("SH3_5", "Social integration, exclusion, prosocial behaviour"),
                    ("SH3_6", "Social attitudes and beliefs"),
                    ("SH3_7", "Social influence; power and group behaviour"),
                    ("SH3_8", "Social policies, welfare, work and employment"),
                    ("SH3_9", "Poverty and poverty alleviation"),
                    (
                        "SH3_10",
                        "Social aspects of teaching and learning, curriculum studies, education and educational policies",
                    ),
                    ("SH3_11", "Communication and information, networks, media"),
                    ("SH3_12", "Digital social research"),
                    ("SH3_13", "Social studies of science and technology"),
                ],
            ),
            "SH4": (
                "The Human Mind and Its Complexity",
                [
                    (
                        "SH4_1",
                        "Cognitive basis of human development, developmental disorders; comparative cognition",
                    ),
                    ("SH4_2", "Personality and social cognition; emotion"),
                    ("SH4_3", "Clinical and health psychology"),
                    ("SH4_4", "Neurocognitive psychology"),
                    ("SH4_5", "Attention, perception, action, consciousness"),
                    ("SH4_6", "Learning, memory; cognition in ageing"),
                    ("SH4_7", "Reasoning, decision-making; intelligence"),
                    (
                        "SH4_8",
                        "Language learning and processing (first and second languages)",
                    ),
                    ("SH4_9", "Theoretical linguistics; computational linguistics"),
                    ("SH4_10", "Language typology; historical linguistics"),
                    (
                        "SH4_11",
                        "Pragmatics, sociolinguistics, linguistic anthropology, discourse analysis",
                    ),
                ],
            ),
            "SH5": (
                "Texts and Concepts",
                [
                    ("SH5_1", "Classics, ancient literature"),
                    (
                        "SH5_2",
                        "Theory and history of literature, comparative literature",
                    ),
                    ("SH5_3", "Book studies"),
                    ("SH5_4", "Philology; text and image studies"),
                    ("SH5_5", "Palaeography and codicology"),
                    ("SH5_6", "Philosophy of mind, philosophy of language"),
                    ("SH5_7", "Philosophy of science, epistemology, logic"),
                    ("SH5_8", "Metaphysics, philosophical anthropology; aesthetics"),
                    ("SH5_9", "Ethics and its applications; social philosophy"),
                    ("SH5_10", "History of philosophy"),
                    (
                        "SH5_11",
                        "Digital humanities; digital approaches to literary studies and philosophy",
                    ),
                ],
            ),
            "SH6": (
                "The Study of the Human Past",
                [
                    (
                        "SH6_1",
                        "Archaeological methods and theory, history of archaeology",
                    ),
                    (
                        "SH6_2",
                        "Prehistoric archaeology, archaeology of non-literate societies",
                    ),
                    (
                        "SH6_3",
                        "Archaeology of early literate societies and early civilizations",
                    ),
                    ("SH6_4", "Medieval and post-medieval archaeologies"),
                    (
                        "SH6_5",
                        "Archaeological science, bioarchaeology, environmental archaeology, geoarchaeology",
                    ),
                    (
                        "SH6_6",
                        "Digital, computational, virtual and geospatial archaeologies",
                    ),
                    (
                        "SH6_7",
                        "Historiography, theory and methods of history, including the analysis of digital data",
                    ),
                    ("SH6_8", "Ancient history, medieval history"),
                    ("SH6_9", "Early modern, modern, and contemporary history"),
                    ("SH6_10", "Colonial and post-colonial history"),
                    ("SH6_11", "Global, transnational, and comparative history"),
                    ("SH6_12", "Social and economic history"),
                    ("SH6_13", "Cultural history, intellectual history"),
                    (
                        "SH6_14",
                        "History of science and technologies, environmental history",
                    ),
                ],
            ),
            "SH7": (
                "Human Mobility, Environment, and Space",
                [
                    ("SH7_1", "Human, economic and social geography"),
                    ("SH7_2", "Migration"),
                    ("SH7_3", "Population dynamics: households, family and fertility"),
                    ("SH7_4", "Social aspects of health, ageing and society"),
                    (
                        "SH7_5",
                        "Sustainability sciences, environment and resources, ecosystem services",
                    ),
                    (
                        "SH7_6",
                        "Environmental and climate change, societal impact and policy",
                    ),
                    ("SH7_7", "Cities; urban, regional and rural studies"),
                    ("SH7_8", "Land use and planning"),
                    ("SH7_9", "Energy, transportation and mobility"),
                    ("SH7_10", "GIS, spatial analysis; digital geography"),
                ],
            ),
            "SH8": (
                "Arts, Cultures and Societies",
                [
                    ("SH8_1", "Social and cultural anthropology"),
                    (
                        "SH8_2",
                        "Kinship, diversities and identities, gender, interethnic relations",
                    ),
                    ("SH8_3", "Religious studies, rituals, symbolic representations"),
                    (
                        "SH8_4",
                        "Cultural studies and theory, cultural identities and memories, cultural heritage",
                    ),
                    (
                        "SH8_5",
                        "Cultural heritage, museums, exhibitions, conservation and restoration",
                    ),
                    ("SH8_6", "History of art and of architecture, visual studies"),
                    ("SH8_7", "Architecture, design, craft, creative industries"),
                    ("SH8_8", "Music studies, sound studies"),
                    ("SH8_9", "Performance studies, arts-based research"),
                    ("SH8_10", "Film and television studies, media studies"),
                    (
                        "SH8_11",
                        "Digital approaches to anthropology, cultural studies and art",
                    ),
                ],
            ),
        },
    },
}


def load_preset(preset_name):
    from waldur_core.structure.models import ScienceDomain, ScienceSubDomain

    preset = SCIENCE_DOMAIN_PRESETS.get(preset_name)
    if not preset:
        raise ValueError(f"Unknown preset: {preset_name}")

    created_domains = 0
    created_subdomains = 0
    skipped_domains = 0
    skipped_subdomains = 0
    already_loaded = []
    conflicts = []

    descriptions = preset.get("domain_descriptions", {})

    with transaction.atomic():
        for domain_code, (domain_name, subdomains) in preset["domains"].items():
            description = descriptions.get(domain_code, "")
            # Presets reuse each other's codes, so a code alone does not say
            # that a domain is the preset's.
            holders = list(ScienceDomain.objects.filter(code=domain_code))
            domain = next(
                (
                    holder
                    for holder in holders
                    if holder.name.strip().casefold() == domain_name.casefold()
                ),
                None,
            )
            if domain is None and holders:
                conflicts.append(
                    {
                        "code": domain_code,
                        "existing_name": holders[0].name,
                        "existing_domain_code": None,
                        "existing_domain_name": None,
                        "preset_name": domain_name,
                    }
                )
                skipped_domains += 1
                skipped_subdomains += len(subdomains)
                continue
            is_loaded = domain is not None
            loaded_subdomains = 0
            if domain is None:
                domain = ScienceDomain.objects.create(
                    code=domain_code, name=domain_name, description=description
                )
                created_domains += 1
            else:
                skipped_domains += 1
                # A domain loaded before the preset had descriptions gets its
                # description now; one an admin described is left alone.
                if description and not domain.description:
                    domain.description = description
                    domain.save(update_fields=["description"])

            for sub_code, sub_name in subdomains:
                sub_holders = list(
                    ScienceSubDomain.objects.filter(code=sub_code).select_related(
                        "domain"
                    )
                )
                if not sub_holders:
                    ScienceSubDomain.objects.create(
                        code=sub_code, name=sub_name, domain=domain
                    )
                    created_subdomains += 1
                    continue
                skipped_subdomains += 1
                if all(holder.domain_id != domain.pk for holder in sub_holders):
                    conflicts.append(
                        {
                            "code": sub_code,
                            "existing_name": sub_holders[0].name,
                            "existing_domain_code": sub_holders[0].domain.code,
                            "existing_domain_name": sub_holders[0].domain.name,
                            "preset_name": sub_name,
                        }
                    )
                else:
                    loaded_subdomains += 1

            if is_loaded:
                already_loaded.append(
                    {
                        "code": domain.code,
                        "name": domain.name,
                        "loaded_subdomains_count": loaded_subdomains,
                    }
                )

    return {
        "created_domains": created_domains,
        "created_subdomains": created_subdomains,
        "skipped_domains": skipped_domains,
        "skipped_subdomains": skipped_subdomains,
        "already_loaded": already_loaded,
        "conflicts": conflicts,
    }
