import { defineConfig } from "hardhat/config";
import { Mnemonic } from "ethers";
import base from "./hardhat.config.ts";

const entropy = process.env.LAB4_ENTROPY;
if (!entropy || !/^[0-9a-f]{32}$/.test(entropy)) {
  throw new Error("Dedicated Lab 4 wallet entropy is required");
}
export default defineConfig({
  ...base,
  networks: {
    lab4: {
      type: "edr-simulated",
      chainType: "l1",
      chainId: 31337,
      accounts: { mnemonic: Mnemonic.fromEntropy("0x" + entropy).phrase, count: 160 },
    },
  },
});
